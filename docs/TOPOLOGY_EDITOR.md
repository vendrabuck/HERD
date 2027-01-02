# Topology Editor Guide

The topology editor is the canvas where you build lab diagrams by dragging devices and wiring them together. This is a user-level guide; see [USER_GUIDE.md](USER_GUIDE.md) for broader app context.

![HERD topology editor showing a seeded six-switch ring topology](img/topology.png)

*A seeded demo topology open in the editor: the edge-layer picker (L1, L2, L3) in the toolbar, the floating equipment palette on the left, six switches and their links on the canvas, and the minimap. Captured from a running seeded stack.*

## Opening the editor

Navigation: **Topology** in the nav bar, then either pick an existing topology to edit or **New Topology**. Everyone signed in can open every topology; only its creator or an admin can save changes to it, and the server refuses anyone else's Save. **Clone** on the list makes a copy that is yours. The canvas is a React Flow grid with a floating equipment palette and a top toolbar.

## The equipment palette

The palette is a floating, collapsible panel in the upper-left of the canvas. You can drag it around by its title bar and collapse it with the `-` button.

The palette lists every DUT (Management-connection device) you have visibility on, plus a collapsible **Dynamic templates** section when any hypervisor-backed template is visible to you (an admin sees all of them; anyone else sees a template only when its hypervisor's device group grants one of their user groups, issue #1053), and a **Network elements** section that is always present.

- Already-reserved exclusive devices are shown by default. Toggle **Show reserved resources** off to hide them.
- Filters: search, template dropdown, topology type dropdown.
- Only an `AVAILABLE` device can be placed. The card of any other device cannot be dragged or added, and hovering it says why (`Not available: RESERVED`, for example), also when you plan for a later window in which it is free.
- Search matches the device name (a case-insensitive substring match); it does not search field values.
- Devices already on the canvas are hidden from the palette. Removing a node from the canvas restores it to the palette.

Regardless of your role, the palette shows Management-type devices and the dynamic templates you can book; infrastructure (L1/L2/L3 switches) is used automatically by the routing system and is not dragged in by hand.

## Dynamic placeholders

Dragging a dynamic template onto the canvas creates one placeholder node per template (dashed purple, tagged DYNAMIC) carrying an editable instance count. Placeholders are planning artifacts, not devices: they cannot be cabled (a connection attempt is refused with a toast, since an instance has no ports), they are never saved into the parent topology (saving with placeholders present says so in the toast; reserve first to keep them), and **Reserve Topology** prefills the reservation's dynamic instances from them, one request per count. A canvas holding only placeholders can still be reserved (dynamic-only bookings are valid).

## Network elements

A network element models infrastructure that is not a device with ports and not driven by HERD: a shared VLAN segment, a management subnet, an external cloud or upstream provider, or a patch-panel trunk. Real labs have this kind of thing everywhere, and modeling it as a fake device (no driver, no port inventory) or as a full mesh of point-to-point device links (accurate but combinatorially noisy for anything more than two devices sharing a segment) is both worse than leaving it out.

The palette's **Network elements** section holds four fixed types, each its own drag card: **VLAN segment**, **Subnet**, **External cloud**, **Patch trunk**. Unlike dynamic templates, this section is not fetched from anything, so it is never absent and never needs an admin to publish something first.

1. Drag a type card onto the canvas, or press its `+` button. It drops in as a dashed, neutral-gray node with an editable label (double-click to rename) and exactly one connection point. Dropping the same type twice is fine; a topology can carry two distinct VLAN segments, each its own node.
2. Draw a line from a device's handle to the element (or select the device and the element and press **Connect selected**) to open the **Attach** dialog, a single port column for that one device (there is no second device-shaped side, since an element has no ports of its own). Select one or more ports, then **Attach**; every selected port becomes its own attachment line to the element, added in one step.
3. Ports already used elsewhere on the canvas, by a device-to-device line or by another attachment, are unavailable here too, same rule as the wiring dialog.
4. Multiple attachments to the same element bundle into one edge with a count badge, exactly like multiple device-to-device connections do.
5. An element-to-element line is refused with a toast; two segments have no device or port between them, so a line drawn between them would not mean anything.

The persistence rule is the opposite of a dynamic placeholder, and it is worth stating plainly because the two dashed node kinds look similar at a glance: **a network element and its attachment lines are saved with the topology**; a dynamic placeholder is never saved (see above). The gray, non-purple dash is the visual cue for which kind of ephemeral-looking node you are looking at.

A network element is a reachability and documentation hub only, nothing more, in this release: attaching a port to one records no driver call, no VLAN, no route, and no ledger row. Two device ports attached to the same element validate as reachable to each other by definition (that is what attaching them to a shared segment asserts), but the element itself is never routed through, and it never becomes part of what a reservation actually provisions. An element is topology-local: it is not a reusable catalog entry, so two topologies that both need "the same" VLAN segment each carry their own independent element node.

CSV export does not carry element attachments (see [BULK_IMPORT_EXPORT.md](BULK_IMPORT_EXPORT.md)); use JSON export/import if you need a byte-for-byte round trip of a topology that includes elements.

## Adding devices

1. Drag a device card from the palette onto the canvas, or press the card's `+` button
   (named `Add to canvas: <device>`), which works from the keyboard too.
2. The device appears as a node labeled with its name and a small device-type icon. A
   `+` add lands at the centre of the visible canvas, or on the nearest free spot
   around it, so adding several in a row never stacks them on one spot. The canvas
   then shows the new node: until you zoom or pan yourself it fits the view to the
   whole drawing after each add; after that it keeps your zoom and only pans to a new
   node that landed out of view (Fit View hands the view back to the automatic fit).
3. Drop duplicates are prevented: dropping the same device twice is a no-op, and a card
   leaves the palette once its device is on the canvas.

The dynamic template and network element cards have the same `+` button. On a read-only
canvas (an ended reservation's as-built record, a fork history preview) and while you
view an older version of a topology, the palette shows no `+` buttons, the toolbar shows
no **Connect selected**, and a drop adds nothing: Exit preview puts back the canvas you
had, so anything added there would be lost.

Nodes can be repositioned by dragging, or from the keyboard: Tab to a node, press Enter
to select it, then use the arrow keys. Positions are saved with the topology when you
save.

## Drawing connections

Without a pointer, select the two nodes (Tab to the first and press Enter, Tab to the
second and press Control+Enter, Command+Enter on macOS) and press **Connect selected** in
the toolbar. It opens the same surface a drag between them would. The note beside it says
why it is unavailable (for example "Ctrl-click (Cmd-click on a Mac) a second device to connect them" or the topology
type mismatch) or which pair it will connect.

Click-and-drag from one device's handle to another's to open the **wiring dialog**, titled
"Wire {source} to {target}". It shows the source device's ports as a column on the left,
the target device's ports as a column on the right, and an open wiring area between them,
so you can wire any number of port pairs in one session instead of one round trip per
connection.

1. Draw a line between a port on each side: either drag from one port to the other, or
   click a free port then click its counterpart (the click-to-connect path works
   identically, useful without a mouse). Each drawn line gets a small `L1`/`L2`/`L3` pill
   at its midpoint; click the pill to change that line's layer or delete it. A "New
   lines" control in the header sets the default layer for lines you draw next. The
   layer is recorded on the canvas as the line's intended layer; provisioning derives
   L2 and L3 from the resolved path instead of reading it (see below).
2. Ports already used, either by an earlier line in this session or by an existing canvas
   edge, are grayed out and tagged `WIRED`; clicking one explains why instead of letting
   you reuse it. A port with a registered physical cable is tagged `CABLED`
   (informational only, still selectable); an uncabled port is tagged `no cable`
   (informational too, mirroring the old `(no cable)` warning). Hovering a port says
   what its tag means, and a screen reader reads the same text as the port's
   description: "Cabled: patched into the lab, so a line on this port can be wired" or
   "No cable: nothing is patched to this port, so a line on it cannot be wired".
   A port at an end of a connection an admin shared between two switches is tagged
   `backbone` and cannot be chosen as the end of a line: its row is grayed out, a click
   says why, and a drag or Connect 1:1 passes it by. Quick connect lists it as
   `(backbone)`, disabled, and the element attach dialog tags it the same way.
3. **Connect 1:1 in order** pairs every remaining free port on both sides top to bottom in
   one click, for the common case of wiring two same-size switches straight across.
   When both sides are one device (a line drawn from a device back to itself), it joins
   neighbouring ports instead, and a port is never joined to itself.
4. **Review (N)** expands a summary strip listing every line before you commit.
5. Click **Add N connections** to add every drawn line to the canvas at once. **Cancel**
   or the dialog's close button discards the whole session.

When two or more connections end up between the same device pair, the canvas renders them
as one bundled edge with a count badge (for example "3 connections"); click the badge to
expand the per-connection list, which also shows each connection's own path/cabling
status and its own delete control.

**Issue #531 resolution:** provisioning honors each line's own ports: cabling's
fork-save resolver resolves every canvas edge against that edge's
`source_port_name`/`target_port_name` when present, so N connections between the same
device pair provision as N distinct wires, not one. The per-line **layer** is a canvas
annotation only, by decision (ADR 0009 option C): every provisioned hop is recorded as
L1, and the execution service derives L2 VLAN membership and L3 route adjacency from
the resolved path hops rather than from a layer read off the fork row. Picking `L2` or
`L3` for a line changes how it is drawn and grouped on the canvas; it does not change
what provisioning configures.

### Quick connect

For a single connection, toggle **Quick connect** in the toolbar before drawing a line. It
opens a compact popover instead of the full dialog: pick one port on each side and a
layer, then **Connect**. The popover's **Open wiring dialog** link escalates to the full
dialog for the same device pair without losing your place, if you decide you want to wire
more than one pair after all.

### Topology-type enforcement

Physical and cloud devices cannot be mixed in a single topology. Dropping a device onto
the canvas is never blocked by topology type; the check runs when you connect an edge
between two devices. Drawing an edge between a physical and a cloud device is rejected
with a toast (`Cannot connect PHYSICAL and CLOUD devices: topology types must match`)
and the edge is not created. The reservation service also validates uniformity at
create-reservation time, and the database enforces the `topology_type` enum, so the rule
holds even if a client bypassed the editor.

## Edge visual indicators

Every edge you draw is checked against the physical cabling graph. The check applies to L1, L2, and L3 edges; L2 and L3 are logical overlays, but they still need a real path through the underlying cabling for the connection to mean anything.

Once an edge is added, it renders with one of several badges:

- **Green stroke + "N hops"**: a route exists through the switch infrastructure. N is the hop count.
- **Red stroke + "no path"**: no route exists between the two devices. Either they sit in physically isolated fabrics (a common case in multi-lab deployments where DUTs at different sites share no cabling) or the relevant switches are missing from inventory.
- **Red stroke + "uncabled port"**: one or both selected ports are not physically cabled. This takes precedence over the path badge.
- **Red stroke + "no cable path on the chosen ports"** (live reservation edits only): the line's two ports are each cabled, but no cable path joins them, so the fork save will not wire it (issue #1066). The pathfind check above judges only the device pair, so this comes from the server's check of the autosaved draft; hover the label for the reason. Any other reason that check reports on a line (for example `device not found`) shows the same way, in words. The mark appears after the next draft autosave; it clears when a later autosave answers otherwise or the canvas is replaced (a preview, a diff, leaving either, or a restore), and a commit refreshes the `no cable path on the chosen ports` marks from the lines the save skipped. Unlike the other red badges it does not block **Commit to reservation**: the live-edit bar counts these lines instead, and the save wires every other line.
- **Default stroke (no badge)**: an edge whose pathfinder request is still resolving, or which sits in a state with no result yet.

A red edge is a hard signal: the **Reserve Topology** button is disabled whenever any edge is red, and in a live reservation edit **Commit to reservation** is disabled while any edge fails the editor's own checks ("no path" or "uncabled port"; the draft check's marks above do not disable it). The reservations service applies the same check server-side, so reserving via the API does not bypass the gate. The server-side check honors an edge's chosen ports by the same rule the fork save uses: an edge whose chosen ports have no cable path between them is refused with the reason `no_port_path`, never accepted on the strength of some other port pair (issue #1007). It also refuses the booking outright (422 `topology_device_not_member`) if the topology's canvas names a device you have not included in the reservation's device list; add every canvas device to the booking first (issue #701). The message names each device left out; the usual cause is a device you took off the canvas and have not saved yet.

### Connectivity check

The check uses the cabling service's batch pathfind endpoint (`POST /cabling/pathfind/batch`), which builds the `Connection` adjacency graph once per request and resolves every edge's device pair against it in memory. Every canvas load resolves the state of every edge in one batched call. When you draw a new edge, change endpoints, or an admin updates physical cabling, the affected edges revalidate automatically and immediately reflect the latest cabling state.

To express overlay links between physically isolated sites (for example, an MPLS tunnel between two labs), add a virtual device representing the tunnel and cable it into both fabrics in the cabling service. The validator then sees a real path and the topology edge turns green.

You can also see pathfinding output per reservation on the **Routes** tab of the reservation detail modal; that tab batches pathfinding for every DUT-to-DUT pair.

## Layer 3 routing intent (ADR 0014, issue #34)

Selecting exactly one device node whose device is a **Layer 3 Switch** opens a **Routing**
panel: the device name, a table of its routes (destination, next hop, interface, virtual
router), an **Add route** button, and a per-row **Remove**. The panel does not appear for a
proposal (ghost) node, in fork version preview or diff mode, or when more than one node is
selected. Every edit writes to the node's `data.l3.routes` in the canvas the same way any
other canvas edit does: it is ordinary node data, so it rides fork commit, autosave, and
restore preview along with the rest of the node, and is saved with the topology or the fork
draft exactly like positions and edges are. A next hop or virtual router left blank is
stored as absent, not as an empty string; removing a switch's last route clears its routing
intent entirely rather than leaving an empty table behind. Destination and interface are
required to add a row (the **Add route** button stays disabled until both are filled), but
neither field is validated as a real address in the browser: the server is the sole
authority on whether a route is well-formed and usable (see Validation below). Editing an
existing row commits on blur or Enter rather than on every keystroke, and every field
(destination, next hop, interface, virtual router, on both existing rows and the add-row
draft) is capped at 64 characters, matching the server's own field-length limit.

**Import from device config** loads the switch's newest config version and copies its
`routes` (destination, next hop, interface) into the table, leaving `virtual_router` blank
on every imported row, since the config schema's `routes` entries carry no virtual router
of their own (the schema's separate `virtual_routers` list is what a typed virtual router
name is checked against). If the table
already has rows, importing asks for confirmation first and then replaces the table
outright; it does not merge. The **Import from device config** button is disabled (labeled
"Importing..." while a fetch is in flight) until the switch's config version has loaded, and
stays disabled with no config version to import from.

A switch with at least one route shows a small route-count badge on its canvas node (for
example "2 routes") so routing intent is visible without opening the panel. The badge turns
red when the most recent validation found a problem on that switch.

**Validation.** The editor does not validate routing intent as you type. It is checked at
three points, each surfacing the same kind of problem list:

- **Saving a standalone topology** (not a reservation's live-edit fork) that carries any
  routing intent runs a validation pass right after the save completes. A clean result shows
  nothing new; a problem shows a toast naming the first three problems as
  `<device>[<index>] <reason>` (a switch-level problem shows `-` for the index), turns the
  affected switch's badge red, and adds a reason line under the offending row in the Routing
  panel (or at the top of the panel for a switch-level problem).
- **Saving a reservation's live-edit fork** runs the same check as part of the save itself:
  a routing problem refuses the save outright rather than saving broken intent, with a
  "Routing intent refused: N problems" toast and the same badge/reason-line treatment. A
  canvas shape the panel could not have produced (rare, and worth reporting rather than
  hiding) toasts "Routing intent malformed: ..." instead, and so does a switch given more
  than 1,000 distinct routes (issue #1493): "Routing intent malformed: switch <device name>
  has <count> distinct routes; a switch carries at most 1000". If the switch's config could not be
  read at all (inventory unreachable), the toast reads "Could not verify routing intent:
  inventory unavailable" and nothing is saved.
- **Creating a reservation** from a topology with routing intent runs the same check as part
  of booking; a problem refuses the reservation with a "Reservation refused: routing intent
  has N problems" toast and the same badge/reason-line treatment, so you can fix the routes
  (or the switch's config) and try again. This gate validates the topology's PERSISTED
  canvas, not the editor's live draft, so **Reserve Topology** asks you to save first when
  the canvas on screen is not the saved one: a route, a line, or a device you changed (see
  "Reserving a canvas you have not saved").

One reason, `l3_duplicate_route`, is informational rather than a problem: it never counts
toward the "N problems" total, never turns a switch's badge red, and never refuses a save
or a reservation. It renders as an amber note under the affected row instead of a red one,
naming the row as a duplicate of another route on the same switch, harmless because a
duplicate simply collapses in the set the switch actually applies.

The reasons you may see, in plain words:

| Reason | Meaning |
|---|---|
| `l3_malformed` | The routing data on this node is not shaped the way the editor writes it, which should not happen through the Routing panel itself; or the switch has more than 1,000 distinct routes, counted over every node naming it with a duplicate counted once (issue #1493), which the panel does not stop you from entering. |
| `l3_not_a_router` | The device is not a Layer 3 Switch, so it cannot carry routes. |
| `l3_switch_unconfigured` | The switch has no config version, or its config lists no interfaces; import a config first, or configure the switch, then add routes. |
| `l3_switch_unattached` | Nothing on the canvas actually wires to this switch, so its routes would serve nothing. Which of its interfaces are wired is a separate, per-route check: see `l3_interface_unwired`. |
| `l3_bad_destination` | The destination is not a valid IP network (e.g. not a parseable address or prefix). |
| `l3_bad_next_hop` | The next hop is set but is not a valid IP address. |
| `l3_unknown_interface` | The interface name does not match any interface in the switch's config. |
| `l3_interface_unwired` | The interface exists in the switch's config and is a physical one, but nothing on the canvas wires the port it maps to. A route out of a port with no cable behind it cannot forward, so the switch being wired somewhere else is not enough. Interfaces the config marks `kind: logical` (loopbacks, SVIs, a dummy interface inside a virtual router) are exempt. |
| `l3_next_hop_unverifiable` | The next hop is set, but the named interface has no IP address (or no prefix length) to check it against. |
| `l3_next_hop_outside_interface` | The next hop is set, but it does not fall inside the named interface's own subnet. |
| `l3_unknown_virtual_router` | The virtual router name does not match any virtual router in the switch's config. A switch whose config declares no virtual routers at all refuses every route that names one. |
| `l3_interface_outside_virtual_router` | The virtual router exists, but the named interface is not one of its member interfaces, so a route through it would not belong to that virtual router. |
| `l3_interface_bound_to_virtual_router` | The route names no virtual router, but its interface belongs to one. An interface inside a virtual router is not in the default routing table, so a default-table route through it could never be installed. |
| `l3_duplicate_route` | Informational, not a problem: another row on this switch has the same destination, next hop, interface, and virtual router. |

The Routing panel outlines the box a reason is about, so a virtual router problem
points at the **Virtual router** field and
`l3_interface_bound_to_virtual_router` (which fires on a route with no virtual
router at all) points at **Interface**.

A route's `destination` is canonicalized on the server the way a routing table normally
is: `10.0.0.5/24` is stored as `10.0.0.0/24`, and a bare address gets an implicit host
prefix (`/32` for IPv4, `/128` for IPv6). The Routing panel never rewrites what you typed,
so the table can show your original text even after a save; this is cosmetic for display,
but the Compare view diffs the raw text you typed, not the canonicalized form, so two
versions written differently for the same network (`10.0.0.5/24` in one, `10.0.0.0/24` in
the other) show up there as a routing change even though the switch treats them alike.

## Saving

A topology's name is set once, at creation, on the Topology list page (**New Topology**);
the editor itself never prompts for a name. Beside **Save** in the editor toolbar is an
optional field, **Describe this change (optional)**: leave it blank or say what changed,
then click **Save**. There is no confirmation step. Every save updates the existing
topology.

The canvas is persisted by the cabling service under `/cabling/topologies/{id}`; the payload includes node positions, edge layers, and the currently selected layer filter. When you reopen the topology, the canvas loads exactly as you left it.

Save never replaces a canvas that was stored after yours was loaded (issue #1813). If the topology was saved from another tab, restored, renamed, or imported since the editor loaded it, Save stores nothing and a **Topology changed** dialog offers **Reload** (show the stored canvas and drop the changes on your screen), **Overwrite** (save your canvas in place of the stored one), or **Keep editing**. If you had opened an older version with **View** in the meantime, that view ends as the dialog opens, so the canvas behind it, and the one Overwrite saves, is yours.

When no usable answer to a Save comes back (the connection drops or the server fails), the editor reads the topology again before it says anything (issue #1865); **Save** reads **Saving...** meanwhile, for at most 15 seconds. If the topology holds your canvas, the Save counts as any other and you see **Topology saved**. If it does not, a message says the topology, read again, did not hold the save; if it cannot be read either, a message says the topology may have been saved. Both stay until you close them or save again, and your canvas stays on the screen. Saving again is safe: if the topology changed in the meantime, by that Save or by someone else, the **Topology changed** dialog opens instead of anything being replaced.

While another person has a pending or active reservation on the topology, a Save that changes its canvas is refused unless you are an admin, and the message names the reservation by its purpose and owner, or as "another user's reservation" when you may not see it (issue #2344).

**Clear canvas** removes every device and connection from the canvas after one confirmation. Nothing is stored until you save; in [live-edit mode](#live-edit-mode-editing-a-reservations-topology) the empty canvas is autosaved as the draft, and a commit refuses a canvas with no device, so the wiring stays as it is.

### Reserving a canvas you have not saved

A reservation gets the devices, lines, and routes of the topology as last saved. When the canvas on screen differs from it in one of them, **Reserve Topology** asks **Save before you reserve?**: **Save and reserve** saves the canvas and opens the reservation form, and **Keep editing** goes back with nothing reserved. On a topology you may not save it says **You cannot save this topology** and offers **Clone topology**, which puts the canvas on screen in a topology of your own and opens it; to reserve the saved one instead, reload the page first. A moved device, a renamed network element, one with no line, or a dynamic placeholder does not ask. **Create** reads the saved topology once more, so when somebody else saved other devices, lines, or routes while the form was open, it asks again and reserves nothing.

## Topology templates

**Save as Template** in the toolbar stores the topology's saved canvas as a template under a name of its own, with each device replaced by a role named after the device's template. It takes the topology as last saved, so save first.

The **Topology templates** link on the Topology list page opens the list of templates. **Use** makes a new topology: give it a name, pick a device for each role, and click **Create**. Everyone signed in can see and use every template; only its creator or an admin sees **Delete**, which leaves the topologies made from it alone.

## Version history

Every save writes a new version unless the canvas is the same as the stored one, so you can roll back without cluttering the list with no-op entries. Save does not store which devices are selected, a drag in progress, or the size a device is drawn at, so selecting, zooming, or a drag that ends exactly where it began never makes a version on its own (issue #1655); the editor has no snap grid, so a device dragged back by hand rarely lands on the exact position it had. Save stores each device's name and status as inventory reported them when the editor opened, and each link's path status, but the server does not count them when it decides whether the canvas changed (issue #1658): a Save after a device was renamed or changed status (a reservation starting or ending changes it), or after a path changed, makes no version and is not refused by another user's reservation when you changed nothing on the canvas, and the stored topology takes the new names and statuses. The same holds for a topology last saved from the editor before drawn sizes were dropped, and for one whose canvas was last written outside the editor (an API create, an import, a raw PUT, a topology made from a template).

- Open the **History** sidebar from the toolbar to see the full version list (newest first), with the author name and saved timestamp. The sidebar opens over the right side of the canvas, below the toolbar, so Save and the other toolbar buttons are not covered by it while it is open; its close button or the **History** button closes it.
- **View** opens a version in a read-only view so you can check the state before restoring; the button reads **Previewing** while that version is open. **Save**, **Save as Template**, and **Reserve Topology** are not available meanwhile, since they act on your canvas and not on the version you are viewing; each says so when you point at it. **Exit preview** puts your canvas back, and **Restore** makes the version yours.
- **Restore** rolls the current canvas back to that version, shown the way a reload would show it: each device with its current name and status from inventory (issue #1653). Restore is blocked when an active or pending reservation still references the topology; cancel or wait for the reservation to release and try again. A restore keeps running when its dialog is closed or you leave the editor: a refusal then shows as a toast, and a success closes no dialog opened since (issue #1659). If no usable answer comes back (the connection drops or the server fails), the editor reads the topology again: when the restore was stored, the restored canvas is shown as usual; when it was not, a message says so and your canvas stays; when the topology cannot be read either, a message says the restore may have happened, and your next Save is refused if it did (issue #1813). The confirmation dialog's optional description field is pre-filled with the placeholder "Restored from v<N>" and lets you optionally restore the topology name as well; the restored version is saved as a new entry at the top of the list.
- **Compare**: tick exactly two versions and click Compare to see six sections: **Nodes added**, **Nodes removed**, **Nodes modified**, **Edges added**, **Edges removed**, **Edges modified** (with before/after JSON for each modified node or edge).

Permissions: restoring requires admin or the topology's original creator; any authenticated user with read access to the topology can view the version list and run a diff.

The History sidebar above is for standalone topologies. A reservation's topology fork (see the next section) has its own version list with the same visual pattern, plus its own Preview/Diff/Restore actions described there.

## Live-edit mode (editing a reservation's topology)

When you open the editor bound to a reservation (from the reservation detail modal's **Edit topology** button, which navigates to `/topology/<id>?reservationId=<id>`), you are not editing the shared master topology. You are editing the reservation's **fork**: a private working copy created when the reservation activated. Your edits never touch the parent topology or its version history.

- **Editing live reservation banner.** A blue banner marks the mode and shows the current device count and autosave status. Edits autosave as loose drafts ("Draft saved" / "Saving draft..."), so an in-progress change survives leaving and returning. Each time you open the editor it reads the stored draft first, and nothing can be edited or committed until that draft is on screen; if it cannot be read, the editor says so and offers Retry.
- **Dynamic instances.** The machines HERD made for the reservation are on the canvas, right of the drawing, each with its name and the words "No ports". You can move them. **Delete** and **Clear canvas** leave them where they are, a restored version comes back with them, and no commit takes one off the reservation: only **Edit Resources** gives one up, which destroys it. A reservation booked with no topology opens the same way once it holds an instance.
- **Commit to reservation.** Committing reconciles the fork: release-before-build set arithmetic in one transaction, appending a new fork version. A result toast reports "Fork saved as vN" with released, built, and unchanged counts, expandable to the exact connections. A line drawn on chosen ports that no cable path joins is never wired on other ports (issue #531); the save still completes, and the toast lists each such line by device and port under "N lines not wired: no cable path on the chosen ports" and stays until dismissed (the save response's `constrained_edges_skipped`, issue #1007). Such a line also turns red on the canvas once a draft autosave reports it, and the live-edit bar counts it ("N lines failed the last draft check"), but it does not block the commit (issue #1066). The commit is blocked while the editor's own check finds an edge with no physical path. Every canvas node's device must be part of the reservation's device set before the fork save runs, so committing PATCHes any newly drawn device into the reservation FIRST and only then saves the fork. When that PATCH is refused, the commit stops, nothing is saved, and a toast says why; one reason is a line of the last committed canvas, between devices that stay, that has lost its cable path, and then you commit without the new devices first. A device that leaves the reservation while the save runs makes the save fail with 409, and the toast names it. A device you removed from the canvas is the opposite order: it is PATCHed out of the reservation's device set only AFTER the save succeeds, also when the topology the reservation was booked from draws it (issue #2240). If that PATCH fails, the canvas is saved all the same, and a message that stays until you dismiss it names the devices whose removal was refused or not confirmed, gives the reason, and says what to do. A booked device the canvas does not draw, such as a dynamic instance or one added with Edit Resources, stays on the reservation (issue #2320); Edit Resources takes it off. After you restore a version, commit before you leave the page: otherwise a device that version lacks can stay booked. A commit that would leave the reservation with no device is refused before anything is saved. When the save gets no usable answer, a message says that the Commit may still be stored and stays until you dismiss it or start the next Commit; commit again to make sure. When the server answers that it gave the save up because it took too long, the message says that this attempt was not stored (issue #2425).
- **A newer version was committed.** You and somebody else can have the editor open on the same reservation. If they commit wiring after your canvas was made, your commit stores nothing, and a dialog says so (issue #2387). It lists by name each line, route, and device that **Overwrite** would release. **Reload** puts the newer version on the canvas as your draft and drops your changes; **Overwrite** commits your canvas in place of the newer version; **Keep editing** closes the dialog and leaves your drawing as it is, and the next commit asks again. A newer version that changed no wiring asks nothing. Drafts do not ask either: the last draft saved is the one the editor opens with, whoever drew it, and a commit of it asks when it was made from an older version.
- **Port-conflict dialog.** A commit routes each line around the ports other active reservations hold. If every path for a line goes through a held port, a "Ports already claimed" dialog lists each blocking device and port, with the holding reservation named by its purpose, owner, and booked window when you may see it and "held by a reservation you cannot see" when not. Your drawing stays on the canvas; re-wire the conflicting ports and commit again.
- **As-built (read-only).** After the reservation ends the fork is archived. The button becomes **View as-built** and the editor opens the fork read-only, showing the immutable as-built record of the last wiring the reservation was reconciled to.

Only the reservation owner or an admin can open the fork, and the fork is editable only while the reservation is `ACTIVE`. A `PENDING` reservation has no fork yet, so it offers no topology editing.

### Fork version preview, diff, and restore (issue #622)

The fork's own History sidebar lists its versions the same way the standalone one does, but each row also offers:

- **Preview.** Renders that version's canvas read-only on top of the live draft, with a purple "Previewing version N" banner and an **Exit preview** button. While it is up, editing, drawing wires, and Commit are all locked; exiting restores your draft exactly as you left it.
- **Diff.** Pick a compare target for the row's version, either another version or "current draft", and click Compare. Added and removed devices and connections, and switches whose routing changed, are listed in the panel, and connections are color-highlighted on the canvas (green for added, red dashed for removed). **Exit diff** puts your draft back. Diff shares the same read-only lock as Preview while it is up.
- Closing the sidebar, by its close button or by the toolbar's **History** button, also ends a Preview or Diff and puts your draft back, editable (issue #1908).
- **Restore**, shown only while the reservation is `ACTIVE` (the same rule as the Wiring tab's Retry button). Restore is a canvas operation, never a reconcile: it copies that version's canvas onto the fork's draft and nothing is wired until you run Commit. Because restore does not itself append a version, the panel shows an amber "Draft restored from version N (unsaved)" chip until the next Commit; that Commit is what appends the new version carrying the "restored" marker. Restore is not available while a Commit is under way, and says so when you point at it. From the moment you confirm, the canvas is read-only and Commit and **Use AI** are not available until the restored canvas has loaded. If the server does not answer within 15 seconds, before the restore could be sent, or the browser is offline, the editor says that the version was not restored and your canvas is editable again. If the restore was sent and no usable answer came back, the version may already be your draft: the canvas stays read-only and is neither saved nor committed until you reload the page, open the editor again, or restore again. When the server answers that it gave the restore up because it took too long, the message says that this attempt was not stored, and the canvas is editable again.

## AI generation (optional)

The toolbar includes a **Use AI** button once `GET /api/ai/status` answers; it works when the AI orchestrator is configured and is otherwise greyed out, with the reason on hover. See [AI_GENERATE.md](AI_GENERATE.md) for the full flow (prompt entry, ghost-node preview, Accept / Modify / Reject, commit dialog that creates both the topology and a reservation).

## Keyboard and mouse reference

- Pan: drag empty canvas
- Add to canvas: drag a palette card, or press its `+` button
- Select node: click, or Tab to it and press Enter or Space
- Multi-select: Control-click (Command-click on macOS) or Shift-drag a box; from the
  keyboard, Control+Enter (Command+Enter on macOS) on a focused node
- Move a selected node: arrow keys (Shift moves further)
- Delete selected: `Delete` (the editor binds only `Delete`; `Backspace` does not delete)
- Connect: drag from node handle to another node, or select two nodes and press
  **Connect selected**, opening the wiring dialog; inside the dialog, wire a port pair by
  dragging between the two columns or clicking a port on each side in turn (Tab to a port
  and press Enter works the same way)
- Zoom: mouse wheel, or the `+`/`-` controls in the bottom-left of the canvas. The mini-map sits in the bottom-right and is view-only (no zoom buttons of its own).

## Common issues

- **"Cannot connect PHYSICAL and CLOUD devices: topology types must match"**: you tried to draw an edge between a physical device and a cloud device. Dropping both device types onto the same canvas is allowed; only connecting them is blocked. Create a separate topology for each topology type if you need to wire them independently.
- **Palette is empty**: you have no device visibility. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#empty-device-list) and ask an admin to assign your user group to the relevant device group.
- **Edge stays red with "no path" on L1**: either no physical cabling connects the two DUTs, or the switches between them are missing from inventory. Ask an admin to verify cabling entries.
- **Edge has "uncabled port" badge**: the selected port has no physical connection recorded. Choose a different port or ask an admin to record the cabling.
