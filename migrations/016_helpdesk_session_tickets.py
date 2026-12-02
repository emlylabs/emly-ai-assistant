"""Peewee migration -- 016_helpdesk_session_tickets.py

Which helpdesk ticket a chat already has on a connection, so the ticket a
form opened and the conversation ticket from the same chat become one.
"""
import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False):
    @migrator.create_model
    class HelpdeskSessionTicket(pw.Model):
        id = pw.CharField(max_length=64, primary_key=True)
        bot_id = pw.CharField(max_length=255)
        connection_id = pw.CharField(max_length=64)
        session_id = pw.CharField(max_length=255)
        ticket_id = pw.CharField(max_length=32)
        created_at = pw.DateTimeField()
        updated_at = pw.DateTimeField()

        class Meta:
            table_name = "helpdesk_session_ticket"
            indexes = ((("connection_id", "session_id"), True),)


def rollback(migrator: Migrator, database: pw.Database, *, fake=False):
    migrator.remove_model("helpdesk_session_ticket")
