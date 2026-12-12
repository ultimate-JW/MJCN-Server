import logging
from time import sleep

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from chat.queue import claim_turn, process_turn, ready_rooms

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = '채팅방별 대기 메시지와 만료된 턴을 처리합니다. --once는 한 번 비운 뒤 종료합니다.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            claimed = False
            for room in ready_rooms():
                turn = claim_turn(room.pk)
                if turn is None:
                    continue
                claimed = True
                try:
                    process_turn(room.user, *turn)
                except Exception:
                    logger.exception('채팅 대기 메시지 처리 실패 (room=%s)', room.pk)
            if not claimed:
                if options['once']:
                    return
                sleep(1)
