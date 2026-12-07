"""Peewee migration -- 015_helpdesk_connections.py

One Zendesk, Freshdesk or Zoho Desk connection per bot, and the ledger of
tickets Emly opened. Secrets are stored encrypted by the application; this
migration only creates the columns.
"""
import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False):
    @migrator.create_model
    class HelpdeskConnection(pw.Model):
        id = pw.CharField(max_length=64, primary_key=True)
        bot_id = pw.CharField(max_length=255)
        provider = pw.CharField(max_length=32)
        auth_type = pw.CharField(max_length=16)
        status = pw.CharField(max_length=32, default="pending")
        subdomain = pw.CharField(max_length=63, null=True)
        account_email = pw.CharField(max_length=320, null=True)
        api_token_encrypted = pw.TextField(null=True)
        client_id = pw.CharField(max_length=512, null=True)
        client_secret_encrypted = pw.TextField(null=True)
        data_center = pw.CharField(max_length=16, null=True)
        accounts_server = pw.CharField(max_length=255, null=True)
        api_domain = pw.CharField(max_length=255, null=True)
        org_id = pw.CharField(max_length=32, null=True)
        department_id = pw.CharField(max_length=32, null=True)
        scopes = pw.TextField(null=True)
        access_token_encrypted = pw.TextField(null=True)
        refresh_token_encrypted = pw.TextField(null=True)
        token_issued_at = pw.DateTimeField(null=True)
        expires_in = pw.IntegerField(null=True)
        expires_at = pw.DateTimeField(null=True)
        last_error = pw.TextField(null=True)
        created_at = pw.DateTimeField()
        updated_at = pw.DateTimeField()

        class Meta:
            table_name = "helpdesk_connection"
            indexes = ((("bot_id", "provider"), True),)

    @migrator.create_model
    class HelpdeskTicket(pw.Model):
        id = pw.CharField(max_length=64, primary_key=True)
        bot_id = pw.CharField(max_length=255)
        connection_id = pw.CharField(max_length=64)
        requester_key = pw.CharField(max_length=64)
        ticket_id = pw.CharField(max_length=32)
        created_at = pw.DateTimeField()
        updated_at = pw.DateTimeField()

        class Meta:
            table_name = "helpdesk_ticket"
            indexes = ((("connection_id", "requester_key"), True),)


def rollback(migrator: Migrator, database: pw.Database, *, fake=False):
    migrator.remove_model("helpdesk_ticket")
    migrator.remove_model("helpdesk_connection")
