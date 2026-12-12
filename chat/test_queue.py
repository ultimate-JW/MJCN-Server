from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

from django.core.management import call_command
from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from notices.ai.client import AIClientError

from .models import ChatMessage, ChatRoom
from .queue import TurnReclaimed, claim_turn, enqueue, process_turn
from .tests import _mock_text_response, _mock_tool_call_response, make_user, messages_url


class ChatQueueTests(TransactionTestCase):
    def setUp(self):
        self.user = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.room = ChatRoom.objects.create(user=self.user)
        ChatMessage.objects.create(room=self.room, role='assistant', content='이전 답변')

    def send(self, text, room=None):
        return self.client.post(messages_url((room or self.room).pk), {'content': text}, format='json')

    @patch('chat.services.get_client')
    def test_tool_followups_share_answer_in_arrival_order(self, get_client):
        requests = []

        def model(**kwargs):
            requests.append([m['content'] for m in kwargs['messages'] if m['role'] == 'user'])
            if len(requests) == 1:
                return _mock_tool_call_response('get_course_history')
            return _mock_text_response('{"markdown":"조건을 반영했습니다."}')

        def tool(*args):
            for text in ['B', 'C']:
                response = self.send(text)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.data['queue_status'], 'queued')
            return {'courses': []}

        get_client.return_value.chat.completions.create.side_effect = model
        with patch('chat.services.dispatch_tool_call', side_effect=tool):
            response = self.send('A')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(requests, [['A'], ['A', 'B', 'C']])
        history = self.client.get(f'/api/v1/chat/rooms/{self.room.pk}/').data['messages']
        self.assertEqual([(m['queue_status'], m['reply_id']) for m in history if m['role'] == 'user'],
                         [('answered', response.data['id'])] * 3)

    @patch('chat.queue.generate_assistant_reply')
    def test_final_answer_queues_separate_turns_in_fifo_order(self, generate):
        histories = []

        def model(user, history, **kwargs):
            histories.append([m.content for m in history])
            if len(histories) == 1:
                self.assertEqual(self.send('B').status_code, 202)
                self.assertEqual(self.send('C').status_code, 202)
            return f'응답 {history[-1].content}', []

        generate.side_effect = model
        self.assertEqual(self.send('A').status_code, 201)
        self.assertEqual(len(histories), 1)
        call_command('process_chat_queue', once=True)
        self.assertEqual(histories, [
            ['이전 답변', 'A'],
            ['이전 답변', 'A', '응답 A', 'B'],
            ['이전 답변', 'A', '응답 A', 'B', '응답 B', 'C'],
        ])
        rows = self.room.messages.filter(role='user').order_by('pk')
        self.assertEqual([m.reply.content for m in rows], ['응답 A', '응답 B', '응답 C'])

    @patch('chat.queue.generate_assistant_reply')
    def test_failed_turn_releases_room_and_preserves_unread_question(self, generate):
        def fail(*args, **kwargs):
            self.assertEqual(self.send('B').status_code, 202)
            raise AIClientError('offline')

        generate.side_effect = fail
        self.assertEqual(self.send('A').status_code, 503)
        generate.side_effect = None
        generate.return_value = ('응답 B', [])
        call_command('process_chat_queue', once=True)
        self.assertEqual(self.room.messages.get(content='A').queue_status, 'failed')
        self.assertEqual(self.room.messages.get(content='B').reply.content, '응답 B')

    @patch('chat.queue.generate_assistant_reply', return_value=('완료', []))
    def test_expired_owner_cannot_save_duplicate_reply(self, _generate):
        _, old = enqueue(self.user, self.room.pk, 'A', [])
        ChatRoom.objects.filter(pk=self.room.pk).update(queue_lease_until=timezone.now() - timedelta(seconds=1))
        new = claim_turn(self.room.pk)
        self.assertIsNotNone(new)
        with self.assertRaises(TurnReclaimed):
            process_turn(self.user, *old)
        process_turn(self.user, *new)
        self.assertEqual(self.room.messages.filter(content='완료').count(), 1)


class ConcurrentQueueTests(TransactionTestCase):
    def test_slow_answer_does_not_block_enqueue_or_another_room(self):
        user = make_user()
        room = ChatRoom.objects.create(user=user)
        other = ChatRoom.objects.create(user=user)
        generating, finish = Event(), Event()

        def model(user, history, **kwargs):
            if history[-1].content == 'A':
                generating.set()
                self.assertTrue(finish.wait(10))
            return history[-1].content + ' 답변', []

        def send(room_id, content):
            client = APIClient()
            client.force_authenticate(user)
            return client.post(messages_url(room_id), {'content': content}, format='json')

        def slow_send():
            try:
                return send(room.pk, 'A')
            finally:
                connections.close_all()

        with (
            patch('chat.queue.generate_assistant_reply', side_effect=model),
            patch('chat.queue.classify_and_title', return_value=('제목', '기타')),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            pending = pool.submit(slow_send)
            try:
                self.assertTrue(generating.wait(10))
                self.assertEqual(send(room.pk, 'B').status_code, 202)
                self.assertEqual(send(other.pk, '다른 방').status_code, 201)
            finally:
                finish.set()
            self.assertEqual(pending.result(timeout=10).status_code, 201)
            call_command('process_chat_queue', once=True)
        self.assertEqual(room.messages.get(content='B').reply.content, 'B 답변')
