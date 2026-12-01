"""Per-bot helpdesk ticket sync: Zendesk, Freshdesk and Zoho Desk.

When a visitor submits a widget form that an admin linked to a helpdesk
(``trigger.helpdesk_providers``), a ticket is opened for them in each
linked, connected helpdesk. A second submission while that ticket is
still open adds a private note to it instead of opening another.

Layers, outermost first:

- ``dispatch``  starts a background thread so the visitor never waits.
- ``facade``    loads the bot's connections and runs the strategy on each.
- ``strategy``  decides "note on the open ticket" versus "new ticket".
- ``factory``   builds the adapter stack for one stored connection.
- adapters      (``zendesk``, ``freshdesk``, ``zoho_desk``) speak one vendor's HTTP.
- ``auth``      turns stored credentials into request headers.

Adding a helpdesk: write an adapter, add a descriptor in ``providers``, and
register a builder in ``factory``. Nothing else changes.
"""
