# HERD User Guide

This guide walks a lab engineer through day-to-day use of HERD. If you are an admin setting the platform up, start with [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md) and [ROLES.md](ROLES.md).

![HERD reservations list for a seeded demo user](img/reservations.png)

*Your reservations, with status, topology type, device count, period, and purpose, and the search, status, category, and period filters. Captured from a running seeded stack.*

## Getting started

### Signing in

![HERD sign-in](img/login.png)

*The sign-in screen. Captured from a running stack.*

1. Open `https://<your-host>` (e.g. `https://localhost` for a local install).
2. The first time the site loads, you may see a banner about the system not being configured ("System requires initial configuration. Click the wrench icon to set up HERD."); that is for administrators. The login form is disabled while it shows: ask your admin to finish the [config-service first-run](OPERATIONS.md#config-service-first-run).
3. Click **Register** if you do not have an account, or **Sign in** if you do. Registration gives you the default `user` role; promoting users to `admin` is handled by a superadmin (see [ROLES.md](ROLES.md)). If your admin has wired HERD up to your company's directory (LDAP / Active Directory), the sign-in card shows no **Register** link, and the registration page, opened by its address, answers that local registration is disabled; your account is instead created automatically the first time you log in with your directory credentials, so use **Sign in** and type your directory username (not necessarily your email) into the **Email** field, which accepts a login name without an `@`. If your admin has set up single sign-on, the card shows a **Sign in with** button instead of the form: it takes you to your company's sign-in page and back, and your HERD account is created the first time you come back. An **Administrator sign-in** line under that button, where your admin has turned it on, is for the superadmin alone.

### What you can see

By default a new account is added to the **Not Grouped** user group. Admins decide which device groups that user group can see. If the Inventory or Topology pages look empty:

- Ask an admin to add your user group to the relevant device groups.
- Once groups are assigned, reload the page; the equipment palette and the Inventory table will populate.

Admins see every device; regular users see only devices in groups their user group has access to.

## Reservations

A reservation holds one or more devices over a time window. Creating a reservation is how you claim lab equipment.

### Create a reservation

1. Go to **Reservations** in the nav bar.
2. Click **New Reservation**.
3. Fill in the start time, the end time, and, if you like, a purpose. The dialog books the devices it was opened with: from this list that is none, so add dynamic instances (below), or choose devices on a topology and open the dialog with **Reserve Topology** in the topology editor. Before you save, the dialog lists each chosen device another booking holds in the window as `Busy`, with when it is free again. The start may be at most `RESERVATION_MAX_START_AHEAD_SECONDS` ahead (365 days by default); a later start is refused with `start_time is too far in the future (more than 365 days after now)`, so a mistyped year is caught.
4. Optionally pick a **Purpose category** from the dropdown below the purpose field: a short, fixed list (QA regression, support case replication, feature development, customer demo/POC, training, performance benchmark, other, or an admin-configured variant of that list). It defaults to Unclassified and never blocks submission; you can set or change it later. When your admin has AI purpose classification turned on, the form asks the AI in the background once the purpose is 12 characters or longer or the booking is for a topology, which sends your purpose text and the names and templates of the chosen devices to the configured AI provider before you submit, and prefills the still-untouched dropdown with its top-guessed category alongside a "Suggested: \<category\> \<NN\>%" line and the top three categories as percentage chips. Picking a category yourself always wins: once you touch the dropdown, no later suggestion overwrites it. If the call fails, the line just reads "Suggestion unavailable" and nothing else about creating the reservation changes.
5. Submit. You will see the reservation in your list.

You can also create a reservation from the topology editor's AI flow (see [AI_GENERATE.md](AI_GENERATE.md)).

### Reservation lifecycle

Reservation status shows as a colored badge. The full set of states:

| Status | Color | Meaning |
|---|---|---|
| `PENDING` | yellow | Scheduled for the future; not yet active. When the start time passes the auto-expiration task moves it to `PENDING_PROVISION`, then `ACTIVE`; if the window passes before it activates, it becomes `FAILED`. |
| `PENDING_PROVISION` | amber | HERD is setting the reservation up: it is reserving the devices or, for a booking with dynamic instances, creating them. This takes seconds on a healthy system without dynamic instances; with them it lasts until every instance exists. |
| `ACTIVE` | green | Your reservation is live. Exclusive devices have been flipped to `RESERVED` in the inventory, and downstream provisioning (L1 switch ports, L2 VLANs) has been triggered. |
| `COMPLETED` | gray | The reservation has ended, at its end time or because it was released early, and its devices are released. |
| `CANCELLED` | red | You or an admin cancelled the reservation before its end time. |
| `FAILED` | dark red | The reservation never became active: HERD could not reserve its devices or create its dynamic instances, or its whole window passed before it could start. It holds no devices now; any that were reserved for it while it was being set up are released. The row is kept for audit. Create a new reservation to try again, or check [TROUBLESHOOTING.md](TROUBLESHOOTING.md#reservation-is-failed). |

Transitions you can trigger:

- **Cancel** (`CANCELLED`): stops a reservation and releases its devices. Available on `PENDING`, `PENDING_PROVISION`, and `ACTIVE` reservations. (The Release action appears in the UI only for `ACTIVE` reservations.)
- **Release** (`COMPLETED`): ends an `ACTIVE` reservation early. Frees the devices immediately.

The same rule applies to the buttons on a row, the detail modal, and the bulk actions below: the owner, or an admin or superadmin on anyone's reservation, may cancel or release it (issue #2164). To cancel or release several reservations at once, tick the checkbox on each row of the Reservations list (the box in the header selects every row on the current page) and use **Cancel selected** or **Release selected** in the bar that appears. Changing the page, the sort order, any filter, or the "All reservations" view clears the selection. Each action asks for one confirmation that says how many selected reservations it will act on and how many it will skip and why: a reservation that has already finished, one that is not `ACTIVE` (Release only), or one you may not act on (one you do not own, unless you are an admin) is skipped, never acted on. If none of the selected reservations qualifies, the action is disabled and says why. Cancelling cannot be undone. The page then reports the result, for example "Cancelled 2, failed 1: <reason>" when every failure has the same reason, or just the counts when they differ. Reservations that succeeded leave the selection; reservations that failed stay selected so you can see which ones to retry.

The Reservations list sorts from its column headings (issue #844): **Owner**, **Status**, **Period** (sorts by start time), and **Purpose** (the purpose category). Click a heading once for ascending, again for descending, and a third time to return to the default order (newest created first). **Status** sorts alphabetically by status name. ID, Topology (the topology's name), Type (PHYSICAL or CLOUD), Devices, and Activity (see [Activity and long-running tests](#activity-and-long-running-tests)) are plain headings. Your choice is saved and restored the next time you open the page.

The panel on the left of the Reservations list searches and filters it (issue #959). **Search reservations** matches the purpose text, ignoring case; a term of 8 or more hex digits (the short ID the list shows, or a longer part of the full ID) also matches reservations whose ID starts with it. **Status** limits the list to one status. **Category** limits it to one purpose category, or to **Unclassified** for reservations with none. **Period** shows **Upcoming** (starting now or later), **Current** (started and not yet ended), or **Past** (already ended), by time only, whatever the status. For admins and superadmins the "All reservations" toggle sits at the bottom of the panel. Filters combine with each other, with the sort, and with "All reservations"; any filter change returns to the first page. Your search and filters are saved and restored the next time you open the page, and a saved value that no longer exists (for example a category removed from the list) falls back to All. If the category list cannot be loaded, the page says so beside the filter, with a **Retry** button, and shows the reservations without your saved category filter; the filter stays saved and applies again once the list loads. When nothing matches, the list says so and offers **Clear filters**.

Transitions the system runs automatically:

- **Activate** (`PENDING` to `ACTIVE`): at your reservation's start time.
- **Provision** (`PENDING_PROVISION` to `ACTIVE` or `FAILED`): during create, or at the start time of a scheduled reservation, as soon as the devices are reserved and every dynamic instance exists.
- **Expire** (`ACTIVE` to `COMPLETED`): at your reservation's end time.

### Exclusive vs shared devices

- **Exclusive** devices (DUTs, individual test equipment): only one reservation at a time. Creating a second reservation for the same exclusive device during an overlapping window fails with a conflict.
- **Shared / non-exclusive** devices (network infrastructure switches, shared resources): multiple reservations can run concurrently. Status does not change on reserve/release.

The device's template decides which category it falls in. If a reservation is rejected for conflicts, the response tells you which specific exclusive devices are already booked.

### Activity and long-running tests

HERD measures how much a reservation is used through HERD: driver runs a person or an API token started, scheduled applies, new configuration versions, and commits of the reservation's topology that change a device's connections. HERD's own work, such as setting up the wiring and health checks, does not count. The **Activity** column of the list and the **Activity** block of the detail modal show active hours beside reserved hours, and the block lists each device with its last activity. One action makes the whole clock hour active for that device. HERD sees only actions taken through HERD; a session you open directly on a device is not seen, so a low figure does not mean that the devices were idle.

If your test runs for a long time without anyone touching HERD, say so: on the **Details** tab, under **Long-running test**, type a note if you like and press **Save**. The list then marks the reservation "Long-running test", and the admins' utilization report counts its hours as declared. Only the owner can declare it, change it, or **Clear** it, and only while the reservation is `PENDING` or `ACTIVE`. The declaration changes nothing else: it does not extend the reservation or protect its devices. Everyone who can see the reservation, on the calendar for example, can read the note.

### Dynamic (hypervisor-backed) resources

Some resources do not exist until you book them: virtual machines or containers that a hypervisor creates for your reservation and destroys when it ends. Admins publish these as **dynamic templates**, and you book them from the same Create Reservation modal:

1. In the **Dynamic instances** block, click **Add dynamic instance**, pick a dynamic template, and set a count. A reservation can mix devices and dynamic instances, or be dynamic-only (no devices at all). You see, and can book, only the dynamic templates an admin has opened to one of your groups (through the hypervisor's device group, the same permissions that make devices visible); a template you cannot see is refused as not found. If the block says "No dynamic templates available", none is published or none is open to you. A template whose hypervisor an admin has disabled is refused at booking with a message naming the hypervisor.
2. Submit. The reservation stays in `PENDING_PROVISION` while the hypervisor creates the instances and only turns `ACTIVE` once they all exist. If creation fails after retries, the reservation lands in `FAILED` and any instances that were created are torn down.
3. The detail modal's **Details** tab lists the booked dynamic instances by template and count.
4. Once `ACTIVE`, each instance appears in the reservation as a `CLOUD` device. While the reservation is `PENDING_PROVISION` or `ACTIVE`, the instance's name in the detail modal, on the **Details** tab and on the **Inventory** tab, is a link to the instance's page; once the reservation has ended the instance is destroyed, and its name stays there without a link. Your Inventory page does not list the instance, since for a regular user that page lists devices under test only; an admin's lists it. You can change the reservation's devices (add or remove physical devices) as long as you keep the instance device in the list; leaving it out removes the instance, which is then destroyed.
5. Click **Edit topology** to see the instances on the reservation's own canvas, each with its name, also when you booked with no topology. You can move them. **Delete** and **Clear canvas** leave them there, and no commit takes one off; only **Edit Resources** does. An instance has no ports, so no line can be drawn to one.

You can also plan canvas-first: drag a dynamic template from the topology editor's palette onto the canvas as a placeholder node, set its instance count on the node, and **Reserve Topology** prefills the dynamic instances block from your placeholders (see [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#dynamic-placeholders)). Placeholders are planning aids only: they cannot be cabled and are not saved with the topology. Once the reservation is `ACTIVE`, its own topology shows the instances HERD made from them.

**For admins**, authoring has two parts: register the hypervisor (endpoint, type, credential secret, and the device group whose users may book its templates; none means admins only) under **Admin > Hypervisors**, then create a template with type `dynamic` in the template editor and point it at both a `Hypervisor`-connection-type recipe driver and the registered hypervisor. See [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md#templates) and [DRIVERS.md](DRIVERS.md) for the recipe package format.

### Reservation detail

Click any reservation in the list to open the detail modal. A device that was deleted since the reservation ended keeps the name it had, for the reservation's owner and for admins. Five tabs (plus an AI Assistant tab when the assistant is enabled and you own the reservation; it answers no one else):

- **Details** (default): owner, status, start, end, and purpose (the dialog is titled just "Reservation" and shows no id; the short id is in the list row), plus the purpose category. The reservation owner or an admin can set or change it here from the same dropdown as at creation, in any status including terminal ones, so a completed reservation can still be classified after the fact. Anyone else sees it as a read-only tag. If the reservation carries an AI suggestion (stored by the background classification pass after the reservation ends, or by an admin's Classify now), a muted "AI suggested: \<category\> \<NN\>%" line appears under the category row, with the model's rationale as a tooltip and a "(dismissed)" marker if an admin has already dismissed it on the Purpose Review page. This line is read-only here; accepting, overriding, or dismissing a suggestion is an admin action on that page, not something you do from this modal. The tab also shows the reservation's activity and its long-running declaration (above), its topology type, its devices (the name of one you can open is a link to its page), and the **Cancel** and **Release** buttons. The one exception to the read-only suggestion is for admins: on a finished reservation (COMPLETED, CANCELLED, or FAILED) with no suggestion yet, a **Classify now** button under the category row asks the AI to classify it immediately, and the result is then reviewed on the Purpose Review page like any other suggestion.
- **Inventory**: the devices in the reservation. The name of a device you can open is a link to its page. Expand a row, with the arrow at its left end, to see its ports and what each port is physically connected to.
- **Routes**: for every pair of booked devices, shows the hop-by-hop path through L1 switches computed by the pathfinder. Green badges for reachable pairs, red for unreachable.
- **Wiring**: the applied wiring state across all three layers (L1 cross-connects, L2 VLAN memberships, L3 route pins), with per-row status and a Retry button for failed rows on active reservations. See the topology-editing section for details. If HERD refused to set up the wiring when the reservation started, the Wiring tab says why instead, and every other tab shows "Wiring was not set up for this reservation." with an **Open Wiring tab** button. It names each port in use by another active booking on the reservation's own devices, and only counts any other port the wiring needs. For a port in use, the tab says "HERD keeps trying in the background." and that HERD starts setting up the wiring by itself once the ports are free, the notice then goes away, and you have nothing to do: HERD asks again on its regular check until the port is free, and the owner's modal shows the wiring once it is set up. When the tab says "HERD does not keep trying by itself.", fix the cause and open the reservation's Wiring tab again, which tries again: add a device that is not in the reservation with **Edit Resources**, or correct the topology and save it. Or release the reservation and book again, with every device the topology uses. **Edit topology** stays disabled until wiring is set up. The owner is also notified once per refusal ("Wiring not set up" in the bell), and once more when the refusal clears and HERD starts setting up the wiring ("Wiring no longer blocked"); the "Wiring not set up" checkbox in Settings governs both.
- **Schedule**: status, creation time, start, end, and purpose. The owner or an admin can press **Edit Schedule** on a `PENDING` or `ACTIVE` reservation to change the end time and the purpose; the start time cannot be changed.

The reservation owner, or an admin or superadmin on anyone's reservation, can also click **Edit Resources** to add or remove devices while the reservation is active or pending. You may add only devices you can see. A device already on the reservation can stay, and any device can be removed, also after an admin's change means you can no longer see it. An admin adding to another user's reservation may add only devices that user can see (an owner who is an active admin or superadmin sees every device); the list marks each other device "<owner> cannot see this device", with no Add button, and a save that adds one is refused with "The reservation's owner does not have access to one or more of the devices being added" and nothing changes. On an active reservation, an added exclusive device must be `AVAILABLE` now and free of other bookings until the end time; it is set `RESERVED` once the edit is saved, and a removed device is released back to `AVAILABLE` unless another live reservation holds it. On a pending reservation, an added device only has to be free during the reservation's own window, the same rule a new booking for that window follows, so a device that is busy today but free next week can be added; nothing changes in inventory until the reservation starts. A device the topology draws cannot be removed from a pending reservation: take it off the topology first. If the reservation changes status while you edit (for example it is cancelled, or its start time arrives), the edit is refused with a 409 and nothing is changed; reload and try again. A change of an active reservation's devices, a removal included, needs the cabling service: when that does not answer, nothing is changed, the dialog stays open with your choice, and the message starts with "The reservation was not changed. Try again in a minute." A new end time may not make the reservation longer than `RESERVATION_MAX_DURATION_SECONDS` (30 days by default). Adding a device does not wire it to anything by itself: draw its connections in the topology editor and commit, and the commit is what builds them (removing a device releases its wiring the same way, through the topology reconcile).

### Editing the topology during a reservation

When a reservation goes `ACTIVE`, HERD gives it an editable **fork** of its parent topology: a private working copy you can re-wire during the reservation without touching the shared master template. From the reservation detail modal, the owner, or an admin or superadmin on anyone's reservation (issue #2164), clicks **Edit topology** (another regular user gets no such button, and the editor opened at the fork's address refuses to commit for them) to open the fork in the topology editor's live-edit mode. An admin's draft of another user's fork follows the Edit Resources rule above: the Equipment panel marks the devices the owner cannot see; a marked device is not placed by a drag, by its add button, or by **Modify** on an AI proposal, which names the devices it left out. A draft that still holds a device the owner cannot see (placed before the check answered or when it failed, or brought back by a version restore) is not saved, and the live-edit bar says to remove it. The editor loads the fork, not the parent topology, so the parent's version history stays clean.

- **Load and edit.** The canvas opens on the fork with an "Editing live reservation" banner. Re-wire it exactly like any topology: drag devices, draw or remove L1/L2/L3 links. Each edge is still checked against the physical cabling graph, and an edge the editor's own check turns red (no path, or an uncabled port) blocks committing. A line the server's draft check marks red does not block it (see **Commit** below).
- **Autosave drafts.** Your changes autosave as loose drafts as you work (the banner shows "Draft saved" / "Saving draft..."). A draft is stored without reconciling, so you can leave and come back to an in-progress edit.
- **Commit.** Click **Commit to reservation** to reconcile the fork. The save runs release-before-build set arithmetic: connections you removed are released and connections you added are built, in one transaction, and a new fork version is appended. A toast reports the result ("Fork saved as vN", released X, built Y, unchanged Z) and expands to list the exact released and built connections. A line drawn on chosen ports that no cable path joins is never wired on other ports; the save still completes, and the toast names each such line ("N lines not wired: no cable path on the chosen ports") and stays until you dismiss it. Once a draft autosave has run, such a line is already red on the canvas with that reason on hover, and the live-edit bar counts it; it does not block the commit. The fork is the source of truth for wiring: committing is exactly what reconciles your L1/L2/L3 wiring to the hardware, not a side effect of the reservation's device set. The commit also changes which devices the reservation holds, only by what you did on the canvas: a device you drew is added before the save, and one you took off the canvas leaves the reservation after it, also when the topology you booked from draws it. A booked device the canvas never drew, such as a dynamic instance or a device added with Edit Resources, stays; use **Edit Resources** to take it off. After you restore a version that lacks a device, commit before you leave the page: otherwise the device can stay booked. So can a device you deleted here, when you leave the page before the commit and Edit Resources had taken another device off the canvas, or when you deleted it before an upgrade and had not committed. The page does not say so; **Edit Resources** takes the device off. A refused add stops the commit with nothing saved; a refused removal leaves the canvas saved, and the message names the devices and says what to do next. A commit that would leave the reservation with no device is refused.
- **Port conflicts.** A save chooses each link's path around the ports other active reservations hold. If every path for a link is held, the save is refused with a "Ports already claimed" dialog that names each blocking device and port, and the holding reservation by its purpose, its owner's name, and its booked window when you may see that reservation (an admin always may; anyone else sees their own, or one whose devices they can all see). For any other holder it says "held by a reservation you cannot see". Your drawing is kept on the canvas so you can re-wire the conflicting ports and save again.
- **Wiring status.** After a commit, HERD applies your wiring to the hardware one connection at a time, layer by layer, and the reservation detail modal's **Wiring** tab shows the per-connection result grouped into three sections: **L1 cross-connects** (each switch port pair), **L2 VLAN memberships** (each switch port and its allocated VLAN), and **L3 route pins** (each L3 switch's pinned route count). Every row carries an `ACTIVE` / `RELEASED` / `FAILED` status, the attempt count, and (on a failure) the error: the text the driver returned, or a fixed line when the driver raised or timed out; a failed row whose intent was a release is additionally marked "release pending". A line whose switch is being asked for the change right now reads `CONNECTING`, or `DISCONNECTING` when it is being taken off, until the switch has answered. A row that fails to apply does not roll back your saved wiring; the intent stays durable. Most failures are transient (a driver timeout or a switch login blip): HERD retries them in the background about once a minute while a connection has had fewer than 10 attempts in all, by default (each pass, the first apply included, tries the driver up to three times and counts every try, so a connection that keeps failing stops at 12), and while the reservation is `ACTIVE` you can also press **Retry failed** to reattempt every retryable failed row across all layers now (the toast summarizes every outcome: reconnected, released, superseded, still failing, not retryable, frozen, or already retrying, the last meaning HERD's own background retry was working on that row at the moment you pressed the button, so it was left alone). The next commit also tries a failed L1 connection that is still drawn again, while it has had fewer than 10 attempts by default. A connection marked not retryable cannot be reapplied as recorded (its cabling path changed under the reservation, or the switch's driver package itself is broken; a package that merely could not be downloaded for a moment is retried like any other failure); its recovery is to re-save the fork wiring, which re-resolves the path against current inventory, then retry. The Wiring tab stays readable after the reservation ends as part of the as-built record, but the retry action is offered only while the reservation is `ACTIVE`. A failed row HERD does not retry after the end says that an admin can settle it after checking the switch by hand; a removal that has used up its retry attempts does not say so, and the owner or an admin can retry it, or an admin settle it, through the API. Once settled it is marked "settled by hand" and shows the admin's reason and user id.
- **Fork version history.** The editor's fork history panel lists every commit (newest first) with its timestamp. Each row also offers **Preview** (a read-only render of that version on top of your live draft, with editing, wiring, and Commit locked until you exit), **Diff** (compare a version against another version or your current draft, with added and removed devices and connections listed and color-highlighted on the canvas), and, while the reservation is `ACTIVE`, **Restore** (copies that version's canvas onto your draft; nothing is wired until you run Commit, which is what appends the new version carrying the amber "restore" chip). See [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#fork-version-preview-diff-and-restore-issue-622) for the full walkthrough.
- **After the reservation ends.** Once the reservation is `COMPLETED`, `CANCELLED`, or `FAILED`, the fork is frozen as the immutable **as-built record**: the last wiring the reservation was reconciled to. The detail modal's button becomes **View as-built**, and the editor opens the fork read-only ("AS-BUILT RECORD (READ-ONLY)"). Nothing can edit it after this point. A reservation that ended before its topology was set up has no as-built record: View as-built says so and offers **Back to reservations**.

Two changes from HERD's earlier behavior are worth calling out:

- **Live edits no longer touch the shared parent topology.** Editing during a reservation now edits the fork and appends fork versions only; it does not modify the parent topology or add entries to the parent's version history. The master template stays exactly as saved.
- **`PENDING` reservations no longer offer topology editing.** The fork exists only from activation onward, so there is nothing to edit before a reservation is `ACTIVE`. (Previously, editing a not-yet-active reservation mutated the shared parent topology; that path is gone.)

### Reservation calendar

The **Calendar** link on the Reservations page shows a Gantt-style timeline, one row per device:

- Switch between Day / Week / Month views.
- Cross-user: admins see every reservation. Anyone else sees a reservation, whoever owns it, only when they can see every device in it; one with a device you cannot see is left out whole. If HERD cannot check your visibility right then, the calendar shows "Could not load the calendar" instead of an empty grid; retry in a moment.
- A checkbox per status at the top lets you hide `COMPLETED` / `CANCELLED` / `FAILED` to declutter.
- Click any block to open the reservation detail modal.

Useful for finding a free window before creating a reservation, with one limit: a device can be booked in a reservation the calendar does not show you, so the **Busy** lines in the create dialog are the better check.

### Reporting (admins only)

**Reporting** appears in the nav only for admins; a non-admin who opens its address is
redirected to Topology. It shows a
utilization report for a 7-day, 30-day, or custom window: total reservation-hours, reservations counted, and execution runs at the top; a daily trend chart; a fleet utilization card with per-device utilization rates and an idle-device filter; purpose and activity sections; tables broken out by user, device, group (cost center), topology type, and template; and CSV downloads for most tables. See [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md#utilization-report).

## Inventory

For an admin, the Inventory page lists every device. For a regular user it lists the devices under test (DUTs) they can see: not a switch shared with one of their groups, and not a dynamic instance, which they open from the reservation that holds it (see [Dynamic (hypervisor-backed) resources](#dynamic-hypervisor-backed-resources)). The table has five columns:

- Name
- Template
- Topology (`PHYSICAL` or `CLOUD`)
- Status (`AVAILABLE`, `RESERVED`, etc.)
- ID

Expand a row to see device audit info (who created/modified, when), device-group membership, and the device's ports. Each cabled port shows the device and port at the other end under **Connected To**: a link when you can open that device. When you cannot, you read its name as plain text if the row you expanded is a device under test (DUT), and **Hidden device** if it is anything else, such as a switch.

Click a row to open the device detail page. A left-hand sidebar on that page shows the same audit and group information (created / modified dates, created-by and modified-by names, device groups, and the user groups that have access through each device group), so you do not need to navigate back to the table to see it.

In the panel on the left of the table (issue #957), the Inventory page has a name search
box (a case-insensitive substring match) and three filters: **Status** (`AVAILABLE`, `RESERVED`, `OFFLINE`, `MAINTENANCE`),
**Template**, and **Topology** (`PHYSICAL`, `CLOUD`). Each filter has an **All** option that
applies no restriction. The Template list shows each device template with its vendor and
model, so choosing a template is also how you filter by vendor or model. Filters combine
with each other and with the search; changing any of them returns the table to page one,
and the count next to "All Devices" is the number of matching devices. **Clear filters**
appears whenever a filter or the search is active and resets all of them. When nothing
matches, the table says so and offers the same control. Your choices are saved and restored
the next time you open the page; a saved status, topology, or template that no longer
exists falls back to **All**. If the template list cannot be loaded, the page says so beside the
filter, with a **Retry** button, and shows the devices without your saved template filter;
the filter stays saved and applies again once the list loads. The **Show reserved resources** toggle lives in the topology editor's
equipment palette (Equipment Browser), not on this page; see
[TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#the-equipment-palette).

A **Rows per page** selector on the pagination bar (25, 50, 100, or 200) sets how many
devices the table shows at once; your choice persists across sessions the same way your
saved filters do, per the Settings note below.

### Device configuration

At the bottom of a device's page, **Configuration history** lists the configurations saved for the device, newest first. The version marked **Current** is the one the last successful apply pushed to the device; the others are drafts or older pushes. Anyone who can see the device can read the versions, including their full configuration (**View**), and compare two of them (tick two, then **Compare**).

The other buttons are shown to everyone, and the server refuses them to a person without the right:

- **New version** and **Restore** save a version. An admin, a holder of a `manage` grant on the device, or the owner of an active reservation that holds it may do this. Neither sends anything to the device. **Restore** copies an older version to a new one, and is refused, to an admin too, while a pending or active reservation of another user holds the device.
- **Apply** with **Schedule for** left blank pushes the version to the device at once. Only an admin or a holder of a `manage` grant may do this; the owner of an active reservation schedules the apply instead.
- **Apply** with a time schedules it, at most 30 days ahead by default. The same people who may save a version may schedule one.

A device whose driver is not a `Management` driver stores versions but takes no apply.

**Scheduled applies** lists the jobs and their outcome. A job fires at the first check after its time (every 30 seconds by default), and jobs for one device fire in the order they were due. HERD checks again at that moment whether the person who scheduled it holds a `manage` grant on the device or owns an active reservation that holds it; if neither, the job ends `skipped` with the reason. The admin role alone does not pass this check, so an admin without either uses **Apply** with no time. When HERD cannot check, because a service does not answer, the job stays `pending` and is tried again for about 10 minutes by default, so it can fire late; then it ends `skipped` with a reason that begins `could not check in time`. **Cancel** is there on a `pending` job, for the person who scheduled it and for admins.

## Topologies list

The Topologies page has a filter panel on the left (issue #958): a **Search topologies**
box (matches anywhere in the name, ignoring case) and an **Owner** filter (**All** or
**Mine**). The **Name**, **Owner**, **Created**, and **Updated** headings sort the list:
click once for ascending, again for descending, and a third time to return to the
default order (most recently updated first). Your search, owner filter, and sort are
saved and restored the next time you open the page.

Each row has a checkbox, and the heading checkbox selects every row on the current page.
With rows selected, a bar above the table shows the count, **Delete selected**, and
**Clear selection**. You can delete a topology you created; an admin or superadmin can
delete any topology. The confirmation says how many will be deleted and how many are
skipped as not yours, and lists the names of those it will delete; deleting is permanent.
A row that the server refuses stays selected with the reason under its name. A topology that a pending or active reservation
still uses cannot be deleted, from the row or in bulk: the reason reads "In use by N
reservations"; cancel those reservations or wait for them to end, then delete again. Changing the page, the sort, the search, or the
owner filter clears the selection. From the first letter you type in the search, or from
the change of a filter, until the new list arrives, the rows shown before cannot be
selected or deleted, so a delete never takes a row from the list shown before.

Every signed-in user can open and **Clone** every topology on this list; only its creator or an admin can change or delete it. **Topology templates**, beside **New Topology**, opens the page of canvases saved for reuse (see [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#topology-templates)).

## Topology editor

See [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md) for the full walkthrough. In short:

- Drag devices (and the dynamic templates you can book, as count-carrying placeholders) from the floating palette onto the canvas, or press a card's `+` button to add it at the canvas centre. Every building step works from the keyboard: select two nodes (Enter, then Control+Enter, or Command+Enter on macOS) and press **Connect selected** to wire them.
- Drag a **network element** (VLAN segment, subnet, external cloud, or patch trunk) from the palette to model shared infrastructure that is not a device, then attach any number of device ports to it. Unlike a dynamic placeholder, an element is saved with the topology; it is a reachability and documentation hub only, with no provisioning behind it. See [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#network-elements).
- Click between devices to draw connections at Layer 1 (physical cabling), Layer 2 (Ethernet/VLAN), or Layer 3 (IP).
- Each connection is checked against the physical cabling graph. Edges that have a real route between the two devices turn green; edges that do not (for example, devices in separate isolated labs) turn red and block reservation. The check applies regardless of layer; see [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#edge-visual-indicators) for details.
- Save a canvas as a named topology; it can later feed into a reservation.
- Every save is versioned. Open the **History** sidebar to preview, compare, or restore an older version; restore is blocked while a reservation still references the topology, and the dialog names each such reservation by its purpose and owner when you may see it.
- Selecting a Layer 3 Switch device opens a **Routing** panel where you can add, edit, or import routing intent (destination, next hop, interface, virtual router) for that switch; a route-count badge shows on its canvas node, turning red if a save or reservation finds a problem with it. A route's interface is checked against the canvas wiring, not just the switch: a physical interface whose port nothing on the canvas wires is refused, while an interface the config marks logical (a loopback, an SVI, a dummy interface inside a virtual router) is exempt. A route's virtual router is checked against the switch's own config (the virtual routers it declares and the interfaces each one owns), and applying such a route also needs a driver that declares virtual router support; a switch whose driver does not is refused at provisioning time with nothing sent to the device. See [TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#layer-3-routing-intent-adr-0014-issue-34) for the full reason list and when it is checked.

## AI topology generation (optional feature)

If your admin has configured an AI provider, the topology editor's **Use AI** button works; otherwise it is greyed out and hovering it says why. It takes a prompt (plus optional reference files) and proposes a topology you can accept, modify, or reject. See [AI_GENERATE.md](AI_GENERATE.md) for details.

If the button is greyed out, the feature is off on this deployment or its provider could not start. The check is `ai_is_configured()`: for the default `anthropic` provider, either `AI_API_KEY` (hosted API) or `AI_BASE_URL` (a local Anthropic-compatible endpoint) being set is enough; for `openai_compat`, `AI_BASE_URL` must be set. Nothing you can do as a user; ask your admin if it should be enabled.

## Notifications

A bell icon in the top-right of the header tracks in-app notifications driven by your reservations. It ticks up automatically when any reservation you own starts ("Reservation confirmed"), is updated, is cancelled, completes, or fails. It also warns you before a reservation expires, tells you when HERD could not set up an active reservation's wiring, and tells you when a device in your active reservation stops answering HERD's health checks or answers again. The red badge counts unread items; clicking the bell opens a panel with the latest 20 where you can mark individual items read, delete them, or hit **Mark all read**. The unread count refreshes every 30 seconds while you're signed in.

Beyond the in-app bell, you can also receive notifications on outbound channels: **Email**, **Chat**, and **Webhook**. These are off by default and you opt in per channel from Settings. Channel transport (the SMTP server, the chat channel, the webhook destination) is set up once by your administrator; until they wire it up, opting in is harmless and simply does nothing.

If the feed feels noisy or too quiet:

- Click the bell and choose **Settings** (or head to **Settings** from the top-right link) to open the Notifications section.
- Toggle the **Show in-app notifications** channel off to silence the bell entirely without losing existing history.
- Under **Outbound channels**, toggle **Email**, **Chat**, or **Webhook** on to also receive notifications outside the app. They start off, so you only get what you opt into.
- Use the per-event checkboxes (Reservation confirmed / updated / cancelled / completed / expiring soon / failed, Wiring not set up, which also covers "Wiring no longer blocked", and Device health changes) to opt out of individual event types. Missing entries default to on, so you only need to uncheck the ones you don't want. The expiring-soon reminder fires once, ahead of a reservation's end time.
- Hit **Save**. Only the checkboxes you changed on this page are saved, so a choice saved from another tab or browser for a checkbox you did not touch stays, and the page then shows every choice as it is stored. The change applies to new events immediately; no restart needed.

LDAP-authenticated and local accounts share the same notification prefs; they live under your profile in HERD, not in the directory.

## Settings

The **Settings** page (reachable from the user menu or the bell's Settings link) holds two sections: **Profile** (below) and the Notifications section above. Additional sections (theme, default landing page) are planned; your saved filters, sorting, and page-size choices on the lists are already persisted automatically and don't need a setting here.

Your saved filters, sorting, and rows per page on the Inventory, Reservations, and Topologies lists are read when you sign in. If they cannot be read, a strip under the header says so, with a **Retry** button, and the lists open with their defaults. You can keep working: what you change meanwhile is kept until you reload the page or sign out, and once your settings load it is saved together with everything you had stored. HERD also tries again when you open another page, and when you come back to its browser tab from another tab or after minimizing the window. If a change cannot be saved, the strip says that instead, and HERD keeps the change and tries again in the same way, or with your next change.

## Profile and password

The **Profile** section of Settings shows your sign-in email and username (read-only: they are your login identity) and three fields you can edit:

- **Name** (required): the name shown in the header and on the admin Users page. It starts as your username, or as the name you typed when you registered.
- **Contact email** (optional): where email notifications go. Leave it blank and they go to your sign-in email. A change reaches the notifications service within about 30 seconds.
- **Phone** (optional): digits, spaces, `+`, `-`, `(`, and `)`, with at least one digit, up to 32 characters. It is stored and shown only; HERD never calls or texts it.

Change a field and choose **Save profile**; only the fields you changed are sent. LDAP accounts edit these three fields the same way; the directory still owns the username and sign-in email. Nothing copies the directory into the name: when a directory sync corrects an LDAP account's username, a name that was still the old username keeps showing it until you edit it. Admins and the superadmin can edit any account's profile from **Admin > Users** with the row's **Edit profile** control.

There is no password change in HERD today: no route sets a local account's password after registration. LDAP-authenticated users change their password in the directory; HERD doesn't store one for them.

Forgotten passwords: there is no self-serve or admin reset flow today; ask your administrator.

## Glossary

- **DUT**: Device Under Test. A device you reserve and run tests against. Maps to the `Management` connection type.
- **Template**: A user-defined schema that describes a class of device or port (fields, defaults, which driver to use). Devices reference a template.
- **Driver**: A Python package that teaches HERD how to log into and configure a real piece of hardware. Admins upload drivers; templates point at them.
- **Connection type**: A label on a driver (`Management`, `Layer 1 Switch`, `Layer 2 Switch`, `Layer 3 Switch`, `Hypervisor`) that classifies the device and picks which driver methods are called.
- **Topology**: A saved diagram of devices and their connections. Lives in the cabling service.
- **Reservation**: A time-window claim on one or more devices, optionally tied to a topology.
- **Exclusive device**: A device only one reservation can hold at a time. Status toggles on reserve/release.
- **Non-exclusive / shared device**: Infrastructure that many reservations can share simultaneously. Status does not change.
- **Fabric**: A connected component of the cabling graph: every switch and device reachable through cables, transit switches included. Used for VLAN-conflict avoidance: a VLAN id held by a live reservation anywhere in a fabric is never given to another reservation, and ids are reusable across fabrics that share no cable. The check uses the cabling as it is when the VLAN is allocated.
- **Device group**: A named collection of devices. Device groups control visibility for non-admin users.
- **User group**: A named collection of users. User groups are granted access to device groups.
- **No Pool / Not Grouped**: Seeded default groups a new device or user lands in automatically, so nothing is unassigned on creation.

## Where to look when something goes wrong

- Badge you don't understand: see [Reservation lifecycle](#reservation-lifecycle) above.
- Empty device list or error toast: see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).
- Question about the API: every backend service answers its OpenAPI description at `https://<your-host>/api/<service>/openapi.json` (for example `/api/inventory/openapi.json`; the AI service is at `/api/ai` and the versioned API at `/api/v1`), without a sign-in; most of the routes it describes need a bearer token. The page at `https://<your-host>/api/<service>/docs` shows the same description and lets you try a route; your browser needs internet access for it, because the page loads its script from a public host. For automation, use the versioned API in [EXTERNAL_API.md](EXTERNAL_API.md).
- Help: the **?** icon in the header, beside the notification bell, opens the published [user manual](https://vendrabuck.github.io/HERD/manual/) in a new tab.
- Feature reference: [FEATURES.md](../FEATURES.md) has the full feature list, and [ARCHITECTURE.md](ARCHITECTURE.md) the architecture overview.

For admins, the next stop is [ADMIN_HANDBOOK.md](ADMIN_HANDBOOK.md).
