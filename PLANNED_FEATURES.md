# HERD Roadmap

This document is the forward-looking companion to [FEATURES.md](FEATURES.md). FEATURES.md describes what HERD does today and is the only place a shipped capability is described; this file lists only work that has not shipped. When an item ships, it moves to FEATURES.md and leaves this file.

Items are grouped by when they are expected, not by theme:

- **Now**: being built, or next to be built.
- **Next**: agreed, and waiting on a design or on the Now items.
- **Later**: directions of interest with no committed slot. Some have no open issue; a new issue opens when someone picks one up.

Each entry is a few lines and links its issue when one is open.

## Now

No item is in this group today.

## Next

- **Lab backbone awareness, phases 2 to 6.** Phase 1 has shipped (shared switch-to-switch links, protected backbone ports, path choice around held ports, and a visible refusal at activation; see [FEATURES.md](FEATURES.md)). Still planned, from [ADR 0019](docs/design/0019-lab-backbone-awareness.md): domains and attachments entered by hand with VLAN blocks (phase 2), a lab map (phase 3), learning the switch-to-switch layout by reading the switches (phase 4), AI suggestions and assistant answers about it (phase 5), and Layer 3 protection and sharing of links between Layer 3 switches (phase 6). Wiring never configures the backbone itself. The ADR holds the feature and functional specifications; the owner has decided D1 to D6.
- **An assistant for administrators.** An AI assistant that drafts lab objects from a description or a pasted list, shows the whole plan with every value, and creates it on one confirmation, with the administrator's own token. Shipped so far, off by default (see [FEATURES.md](FEATURES.md)): up to 50 devices from a description and up to 500 from a table or a CSV file, on an existing template or on a new one that the same plan creates. Device groups for the devices of a plan can be planned through the API. Still planned: those groups on the page, a conversation, and access; ports and cables are proposed. It creates only: changing or deleting what exists, secrets, roles, and system settings are out. The design is [ADR 0020](docs/design/0020-an-assistant-for-administrators.md), whose nine decisions the owner has made; the slices are tracked in issue #2589. Built so far: slice 0, the device import's create-only mode; slice 1, the devices and their page (section 8.15 of [the AI features specification](docs/specs/ai-features.md)); slice 2, the long lists and their page (section 8.17 there); and of slice 3 the route that proposes the structure of a template, the record of a confirm's steps, plans that create a template, alone or with devices on it, with their page, and new device groups for the devices of a plan, through the API (sections 8.18 to 8.22 there). The page for the groups of slice 3, and slices 4 to 6, are not built.
- **Connecting virtual machines, and adding them to a running reservation.** A dynamic instance is drawn in its reservation's topology today and cannot be connected. Planned: a line from an instance to a physical device such as a firewall, or to another instance, is wired, retried, and taken down like any other link, with the hypervisor described to HERD as a Layer 2 switch (issue #2653); then a running reservation takes more instances without being put at risk by one that fails (issue #2655); later, a network of its own for each group of lines. The design is [ADR 0021](docs/design/0021-dynamic-instances-in-the-wiring.md), whose fourteen decisions the owner has made. Nothing of it is built.
- **Audit logging.** A tamper-evident record of who did what in the lab, which answers the README's second founding question (what was done, by whom, on what, for how long). The transactional outbox already emits the lifecycle events a trail would record. It needs an ADR before any build work.
- **Published images.** Every deployer builds the service images from a clone today. Planned: images published for each release tag, so an install or an upgrade pulls instead of builds. It has no design yet.
- **Release workflow on the tag.** No workflow runs on a tag today; the release gate (`make everything`) runs by hand on the release commit. Planned: a workflow triggered by a version tag that runs the gate on the tagged commit and then publishes the images and the release.
- **Four named stacks on one host.** Production, development, sandbox, and gate stacks side by side, so that debugging and gate runs never touch the stack that serves users. Extra stacks on their own ports already run (`make stack-up`); the rest is tracked in issue #1748.

## Later

Security:

- **Per-service Postgres roles.** The services connect with one shared database role, and schema isolation holds by convention (no cross-schema foreign keys or joins), as [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) says. Per-service roles would have the database enforce it. It has no design yet.
- **Refresh token in an HttpOnly cookie.** The web app keeps its refresh token in `localStorage`, where any script in the origin can read it; ADR 0016 keeps that model and lists the change as out of scope. Planned: an `HttpOnly; Secure; SameSite=Strict` cookie scoped to `/api/auth/refresh` (issue #1332 added the Content-Security-Policy in the meantime). It has no design yet.
- **Compliance posture, including FedRAMP alignment.** A control-mapping document that ties HERD's controls to a recognized framework. Three of its building blocks have shipped (encrypted-at-rest secrets, group-based access grants, and OpenID Connect single sign-on); the audit trail above is the fourth. Aspirational, not a near-term deliverable.

Product direction:

- **Equivalent free devices.** A refused booking, extension, or device change says which devices are busy and until when. Planned: it also offers free devices of the same template and says what differs (issue #1947), and an AI commit refused for a conflict offers the same (issue #1948).
- **Administration landing page.** A page of cards, grouped and shaped by role, in place of the Administration dropdown (issue #2059).
- **Assistant conversation export.** Export, print, or email a conversation with the reservation assistant (issue #2062).
- **Operator limits on VLAN numbers.** HERD chooses each reservation's VLAN number from 2 to 4094, and an operator cannot narrow that range. Planned: platform settings that name the allowed and the excluded ranges (issue #1768).
- **IPMI driver.** A generic IPMI 2.0 over LAN driver for out-of-band power, chassis, boot device, and event log control of lab devices. It needs a design, since a HERD device has one driver today (issue #1767).
- **SAML 2.0 single sign-on.** ADR 0016 covers OIDC only and defers SAML to a follow-up. A SAML provider would be a fourth authentication method beside local, LDAP, and OIDC. No issue yet.
- **Multi-tenancy and team workspaces.** Organizational isolation so independent teams share one instance without seeing each other's resources, building on the shipped group-based access grants. It would add a tenant identifier to every service's schema and has no design yet.
- **General extension system.** A broader surface for third-party or internal add-ons: custom validators, workflow automations, and integrations beyond device drivers. Webhooks, notification channels, and driver-published schemas have shipped; no first extension point has been chosen.
- **Trunk ports and link aggregation on a reservation's own ports.** A reservation cannot ask for a port that carries several VLANs with tags, or for several ports joined into one aggregated link (LACP), and no shipped driver configures link aggregation. Planned: both, so a reservation can test VLAN tagging and port aggregation. It has no design yet and no issue.
- **Federated labs.** Connect several HERD instances into one searchable view. Its first dependency does not exist: the `/api/v1` facade serves reservations and webhooks only, with no inventory, calendar, or topology read.
- **Mobile views.** Dedicated mobile layouts for the topology and reservation flows. Tables scroll horizontally instead of reflowing and the Administration menu is built for hover (it also opens on a tap), so this is a project of its own and not a first issue.

## How this maps to today

For the full list of shipped capabilities and how to use them, see [FEATURES.md](FEATURES.md), the [docs](docs/) directory (architecture, drivers, AI providers, roles, operations), and the hosted user manual linked from the README.
