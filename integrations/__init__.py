"""Outbound business integrations: CRMs (``crm``) and helpdesks (``helpdesk``).

``integrations.common`` holds what both share: HTTP, OAuth, the token proxy,
host checks and contact-field parsing. Vendor code lives in the feature
packages, never here.
"""
