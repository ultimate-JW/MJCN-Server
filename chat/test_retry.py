from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TransactionTestCase
from rest_framework.test import APIClient

from notices.ai.client import AIClientError

from .models import ChatMessage, ChatRoom
from .tests import _mock_text_response, make_user, messages_url


class RetryMessageTests(TransactionTestCase):
    def setUp(self):
        self.user = make_user()
        self.room = ChatRoom.objects.create(user=self.user)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def retry(self, pk):
        return self.client.post(f'{messages_url(self.room.pk)}{pk}/retry/')

    @patch('chat.services.get_client')
    def test_retry_preserves_category_when_title_was_invalid(self, get_client):
        create = get_client.return_value.chat.completions.create
        create.side_effect = [
            _mock_text_response('{"title":17,"category":"공지"}'),
            _mock_text_response(''),
            _mock_text_response('{"markdown":"접수 안내입니다."}'),
        ]
        failed = self.client.post(messages_url(self.room.pk), {'content': '공지 알려줘'}, format='json')
        self.assertEqual(failed.status_code, 503)
        self.room.refresh_from_db()
        self.assertEqual((self.room.title, self.room.category), ('', '공지'))

        retried = self.retry(failed.data['message_id'])
        self.assertEqual(retried.status_code, 201)
        self.assertEqual(retried.data['content'], '접수 안내입니다.')
        self.room.refresh_from_db()
        self.assertEqual((self.room.title, self.room.category), ('', '공지'))
        self.assertEqual(create.call_count, 3)
        self.assertIn('tools', create.call_args.kwargs)

    @patch('chat.queue.classify_and_title', return_value=('첨부 질문', '공지'))
    @patch('chat.queue.generate_assistant_reply')
    def test_retry_reuses_original_question_file_and_title(self, generate, classify):
        with TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            generate.side_effect = AIClientError('offline')
            response = self.client.post(messages_url(self.room.pk), {
                'content': '첨부 확인', 'attachments': [SimpleUploadedFile('guide.pdf', b'%PDF-test')],
            }, format='multipart')
            self.assertEqual(response.status_code, 503)
            pk = response.data['message_id']
            original = self.room.messages.get(pk=pk)
            file = original.attachments.get()
            self.assertEqual(original.queue_status, 'failed')
            self.room.refresh_from_db()
            self.assertEqual(self.room.title, '첨부 질문')

            def succeed(user, history, **kwargs):
                question = history[-1]
                self.assertEqual((question.pk, question.content), (pk, '첨부 확인'))
                attachment = question.attachments.get()
                self.assertEqual(attachment.pk, file.pk)
                with attachment.file.open('rb') as stream:
                    self.assertEqual(stream.read(), b'%PDF-test')
                # 재생성 도중 버튼을 한 번 더 눌러도 다른 모델 호출을 만들지 않는다.
                duplicate = self.retry(pk)
                self.assertEqual(duplicate.status_code, 202)
                self.assertEqual(duplicate.data['queue_status'], 'processing')
                return '완료', []

            generate.side_effect = succeed
            response = self.retry(pk)
            self.assertEqual(response.status_code, 201)
            replay = self.retry(pk)
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.data['id'], response.data['id'])
            original.refresh_from_db()
            self.assertEqual((original.queue_status, original.reply_id), ('answered', response.data['id']))
            self.assertEqual(self.room.messages.count(), 2)
            self.assertEqual(generate.call_count, 2)
            classify.assert_called_once()
            generate.side_effect = None
            generate.return_value = ('새 답변', [])
            self.client.post(messages_url(self.room.pk), {'content': original.content}, format='json')
            self.assertEqual(self.room.messages.filter(role='user').count(), 2)

    @patch('chat.queue.classify_and_title', return_value=('질문', '기타'))
    @patch('chat.queue.generate_assistant_reply')
    def test_queued_retry_keeps_fifo_and_its_own_turn(self, generate, _classify):
        def send(text):
            return self.client.post(messages_url(self.room.pk), {'content': text}, format='json')

        generate.side_effect = AIClientError('offline')
        pk = send('A').data['message_id']
        turns = []

        def succeed(user, history, take_queued_messages):
            text = history[-1].content
            turns.append(text)
            if text == 'B':
                self.assertEqual(send('C').status_code, 202)
                self.assertEqual(self.retry(pk).status_code, 202)
                self.assertEqual(self.retry(pk).data['queue_status'], 'queued')
            if text == 'C':
                self.assertEqual(take_queued_messages(), [])
            return text + ' 답변', []

        generate.side_effect = succeed
        self.assertEqual(send('B').status_code, 201)
        call_command('process_chat_queue', once=True)
        self.assertEqual(turns, ['B', 'C', 'A'])
        self.assertEqual(self.room.messages.get(pk=pk).reply.content, 'A 답변')

    def test_retry_is_scoped_to_owner_room_and_user_message(self):
        foreign_user = make_user('other@mju.ac.kr')
        other = ChatRoom.objects.create(user=foreign_user)
        failed = ChatMessage.objects.create(room=other, role='user', content='A', queue_status='failed')
        self.assertEqual(self.retry(failed.pk).status_code, 404)
        self.assertEqual(self.client.post(f'{messages_url(other.pk)}{failed.pk}/retry/').status_code, 404)
        assistant = ChatMessage.objects.create(room=self.room, role='assistant', content='답변')
        self.assertEqual(self.retry(assistant.pk).status_code, 404)
        legacy = ChatMessage.objects.create(room=self.room, role='user', content='기존 질문')
        self.assertEqual(self.retry(legacy.pk).status_code, 409)
        failed.refresh_from_db()
        self.assertEqual(failed.queue_status, 'failed')
