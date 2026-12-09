"""Send queued extension follow-gate events to Linksterr now (the cron does it every 5 minutes)."""
from django.core.management.base import BaseCommand

from landing.helpers.follow_gate import flush_outbox


class Command(BaseCommand):
    help = "Send queued extension follow-gate events to Linksterr."

    def handle(self, *args, **options):
        stats = flush_outbox(max_batches=50)
        self.stdout.write(" ".join(f"{k}={v}" for k, v in stats.items()))
