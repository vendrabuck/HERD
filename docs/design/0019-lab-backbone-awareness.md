# Decision: Lab Backbone Awareness

Status: Accepted 2026-12-15; phase 1 is built (released in 0.9.0), phases 2 to 6 are not.
The owner decided D1 to D6 that day: all as recommended except D5,
where the choice is to warn only. No code in this document.

Built so far: the cabling half of phase 1. `sharing` on connections with its chain and its
checks (BB-SHARE-1, BB-SHARE-2, BB-SHARE-4, and the data side of BB-SHARE-3), the
protected-ports read (BB-PROT-1 for shared connections), and path choice (BB-PATH-1 to
BB-PATH-5, and BB-PATH-6 for shared links). Their rules now live in
`docs/specs/topology.md`, section 8.23 (TOPO-SHARE, TOPO-PCHOICE), and TOPO-VAL-15. Choices
the rules below left open were made there:

- the chain of a connection is everything a walk reaches through devices with no driver,
  because HERD records no pairing between a patch panel's ports, so a server cabled to the
  same panel as a trunk makes it unshareable and trunks through one panel change together
  (TOPO-SHARE-2, TOPO-SHARE-3; risk 7);
- BB-PATH-2 is built by storing each link's path on the fork version a save, an
  activation, or a device prune writes; a save keeps a link on it while its cables exist,
  whatever the link's edge id, and a fork saved before that keeps its links by its wires on
  its first save, where rarely one can move (see the limits of `docs/specs/topology.md`)
  (TOPO-PCHOICE-3);
- a link BB-PATH-3 leaves with no path is reported by validation as `layer1_path_taken`,
  refuses a fork save with 409 before anything is built, and at activation the other links
  are built and one warning is logged; validation places links in canvas order as such an
  activation would and stays blind to claims (TOPO-PCHOICE-4, TOPO-VAL-15; risk 9);
- a save starts again from path choice whenever its own wiring changed under it, not only
  when the winner wired one of the same links on another path (TOPO-PCHOICE-5);
- a PATCH names the chain it expects and is refused when the chain is another one; a change
  to shared is also refused while an active fork wires a port it shares, under the keys a
  save takes (TOPO-SHARE-7, TOPO-SHARE-11);
- no create or delete leaves a chain half shared: an exclusive cable that would join a
  shared chain is refused, and so is the delete of a shared cable in a longer chain
  (TOPO-SHARE-12, TOPO-SHARE-13); a driver change in inventory is not seen (risk 8).

The screen half of phase 1 is built too: the Connections page's sharing column, chain list,
and confirmation (BB-SHARE-3), and the "backbone" port label (BB-PROT-6), whose client reads
the protected ports from the connections list every role already gets, so no route was
added (TOPO-SHARE-14 to TOPO-SHARE-16).

Execution's half (BB-PROT-2 to BB-PROT-5 and the unreleased-ports route cabling calls) is
built too; section 2.7 says where its rules live. BB-FAIL-1 is built (RES-FORK-21 to RES-FORK-23 in `docs/specs/reservations.md`). Not built yet: phases 2 to 6.

This record holds two specifications for work that has not been built: a feature
specification (Part 1) and a functional specification (Part 2). They are here and not in
`docs/specs/` because a document there describes only what the code does today. Each rule
in Part 2 moves to its area's specification in the pull request that builds it.

The section "What HERD does today" was checked by reading main at `70c141e3`. The three
results marked "run" were also reproduced there with a throwaway test against the cabling
service on SQLite.

## The problem

A user draws a VLAN link between device A in one row and device B ten racks away. A is
cabled to switch S1 and B to switch S2. S1 and S2 reach each other over the lab's own
backbone: uplinks on a line card, a core the network team runs, perhaps several channels
carried on one fiber. HERD has to know that S1 and S2 are joined, and which VLAN numbers
the join carries, so that it can wire the two ends. It must never configure the part in
between.

## What HERD does today

| Situation | Behavior | Source |
|---|---|---|
| S1 to S2 is recorded as a cable | The path is found. The VLAN is created on both switches, the two device-facing ports join it, and the trunk ports are left alone. This holds only when both ends of the trunk cable are Layer 2 switches. An uplink recorded through a patch panel, or to a Layer 3 switch, is treated as a device port, and HERD adds the VLAN to it. | WIRE-L2-1, WIRE-VLAN-7 |
| A second reservation needs the same trunk | Refused with 409: a cable belongs to one active reservation at a time. | TOPO-CLAIM-1; run |
| Four trunks are recorded, one is in use | The second reservation is still refused, with three trunks free. Path choice does not look at claims and picks the same trunk again. | TOPO-FORK-15; run |
| That refusal happens at activation | The reservation stays `ACTIVE` with no wiring; its owner is shown why and is notified once. The sweep keeps asking cabling, at most 5 reservations a tick in turn, so the reservation is wired once the trunk is free. | RES-FORK-2, RES-FORK-14, RES-FORK-21, RES-FORK-23 |
| S1 to S2 is not recorded | Validation reports `no_path`, and no wiring is built for the link. | TOPO-VAL-4, TOPO-FORK-18; run |
| Choosing the VLAN number | Any number from 2 to 4094 that no live reservation holds among the devices joined by recorded cables. HERD does not know which numbers the trunk carries. | WIRE-VLAN-2, issue #1768 |
| Learning from a switch | Not possible. The driver contracts have no method that reads neighbors, trunks, or VLANs. | `REQUIRED_METHODS` |

So trunks are not absent from HERD. They are modeled as ordinary cables, and that fails in
four ways: a trunk cannot be shared, some uplinks are configured as if they were device
ports, a backbone made of equipment HERD does not manage cannot be described, and nothing
says which VLANs the trunk carries.

## Decisions for the owner

| # | Question | Recommendation | Main alternative | Decision |
|---|---|---|---|---|
| D1 | Is this a new microservice? | No. Cabling owns the facts, execution reads the switches, ai-orchestrator suggests. | A thirteenth service that owns discovery and the map | Accepted |
| D2 | May HERD ever change a backbone port? | Never, not even to add a VLAN to an uplink. The network team gives HERD a block of VLAN numbers that already crosses the backbone. | An opt-in, per uplink, that lets HERD add and remove its own VLANs | Accepted: HERD may not change the VLANs of an uplink |
| D3 | What is the AI's part? | It suggests and explains. Switches supply the facts, and an admin confirms them. | The AI writes the network model directly | Accepted: the AI only ever suggests, and an admin must approve |
| D4 | Must core switches be in the inventory? | No. The backbone is one named object with attachment points. | Every switch and cable on the way is recorded | Accepted |
| D5 | What happens when the backbone no longer matches the record? | Warn, stop using it for new wiring after two contradicting reads, and leave live reservations alone. | Warn only | Warn only: inform the admins, and cut nothing that is running |
| D6 | How much Layer 3 is in the first version? | Protect and display only. | HERD also builds routes across the backbone | Accepted |

D2 has a cost that depends on the vendor. Where a trunk carries a range of VLANs by
default or by an allowed list, the network team sets the range once. Where each VLAN names
its own ports, the team must create every VLAN of the block on the edge switches in advance,
with the uplink as a member. Nokia SR Linux works the second way, and the checked-in
`drivers/srl_l2` creates a VLAN without binding any uplink to it. HERD already leaves in
place a VLAN it did not create (issue #1769), so a block created in advance survives every
reservation. The driver must find such a VLAN by its number. `drivers/srl_l2` looks for the
name `vlan<id>`, so today a block created under other names would give a second VLAN that
reaches nothing (BB-VLAN-9).

---

# Part 1: Feature specification

## 1.1 Purpose

HERD learns how the lab's switches are joined, shows it, and uses it to wire devices that
are far apart. It treats the backbone as something to use and not to manage.

## 1.2 Words used here

| Word | Meaning |
|---|---|
| Backbone | The network, run by the lab, that joins switches to each other |
| Transport domain | HERD's record of one backbone: a name, a kind, and a list of attachments. What is inside it is not recorded. |
| Attachment | One physical switch port that connects a switch in the inventory to a domain. A port-channel is one attachment for each member port. |
| Shared link | A recorded cable between two inventory switches that many reservations use at once |
| Channel | One of several independent Layer 1 paths carried on a single fiber. Each is recorded as its own cable and serves one link at a time. |
| VLAN block | The VLAN numbers the network team has set aside for HERD on a domain |
| Observation | What a switch said about itself when HERD read it |
| Proposal | A suggested change to HERD's record, waiting for an admin |

"Fabric" keeps its present meaning, the set of devices joined by recorded cables, and grows
to include devices joined by a domain.

## 1.3 Who uses it

| Actor | What they get |
|---|---|
| Lab user | Draws a link between distant devices and it works. Sees "via Lab backbone" on the route, with no details of the core. |
| Lab admin | Adds a switch, reviews what HERD learned, confirms it, and sees the lab map |
| Network team | Gives HERD a VLAN block and a read-only account, and keeps control of the backbone |

## 1.4 What a user can do

**Wire across the lab.** The user draws a link from A to B as today. HERD puts A's switch
port and B's switch port in one VLAN that the backbone carries. Many reservations share the
backbone at the same time, each in its own VLAN.

**Know before booking.** If the two switches are not joined, validation says so, as it does
today for a missing cable.

## 1.5 What an admin can do

**Describe a backbone by hand.** The admin creates a domain, gives it a VLAN block, and adds
each switch's uplinks. Two switches and one domain take one form. If live reservations
already use VLAN numbers that would clash, HERD lists them and finishes the join when they
have ended. Drivers, discovery, and AI
are not needed for this.

**Let HERD read the switches.** When a switch is added, and after that on a schedule, HERD
logs in, reads its neighbors, trunks, port-channels, VLANs, and interface addresses, and
logs out. It changes nothing.

**Review proposals.** HERD turns what it read into proposals such as "port `1/1/48` on S1
and port `1/1/48` on S2 both lead to `core-1`: record them as one backbone". Each shows its
evidence. The admin accepts, edits, or rejects it. A rejected proposal does not return unless
the evidence changes.

**See the lab map.** One page draws the switches, grouped by row and rack where those are
filled in, with domains, shared links, and channels. It can be filtered by layer. A link
shows how many reservations use it, when it was last confirmed, and whether the last read
agreed.

**Be told about changes.** When a read contradicts the record, the map marks the link and
the admins get a notification. HERD changes nothing by itself: the admin decides.

## 1.6 What differs by layer

| Layer | What HERD needs to know | What HERD does with it |
|---|---|---|
| Layer 1 | Which matrix-switch ports lead to which far matrix switch, and how many channels are free | Picks a free channel for each link and cross-connects both ends. Channels stay exclusive, because a matrix port holds one cross-connect. |
| Layer 2 | Which uplinks share a backbone, and which VLANs it carries | Picks every VLAN number on those switches from the block, and configures only the device-facing ports |
| Layer 3 | Which interfaces and addresses belong to the backbone | Refuses a reservation route that would touch them, and shows them on the map |

Discovery helps least at Layer 1. A matrix switch passes light and has no neighbors to
report. The far end of each channel has to be entered or imported.

## 1.7 What the AI does

Neighbor tables, trunk lists, and VLAN lists are structured data, so a driver can read them
exactly. A model that guesses a trunk wrongly could join two networks that must stay apart,
so nothing a model says takes effect until an admin confirms it. Its work is where the data
is loose:

- matching a name a switch reports, such as `lab-core-sw1.r12`, to an inventory record
- grouping many uplinks into likely domains and proposing names
- reading pasted `show` output or a cable spreadsheet into proposals, for a switch whose
  driver cannot discover
- explaining in plain words why a read disagrees with the record
- answering "how does A reach B?" in the assistant, from confirmed facts

Every other part of the feature works with AI turned off.

## 1.8 Out of scope

- Configuring, repairing, or monitoring the backbone
- Choosing a route inside a domain, and bandwidth reservation
- Translating VLAN numbers between the two ends: one number is used from end to end
- Building overlays such as VXLAN. A lab that already runs one can describe it as a domain,
  provided it carries the VLAN block.
- Building Layer 3 routes across the backbone (D6)

## 1.9 How we will know it works

1. Two devices on two switches joined only by a domain are wired by one drawn link.
2. Twenty reservations use one backbone at the same time, and no two share a VLAN number.
3. With four channels between two matrix switches, four links are wired and the fifth is
   refused by name.
4. A recorded session of a full reservation shows no configuration command that names an
   attachment port.
5. An admin describes a two-switch backbone by hand in under five minutes.

## 1.10 Delivery order

| Phase | Contents | Useful alone |
|---|---|---|
| 1 | Shared Layer 2 links and their protection, path choice that avoids ports in use, and a visible failure when activation wiring is refused | Yes: recorded trunks work for more than one reservation |
| 2 | Domains and attachments entered by hand, VLAN blocks | Yes: the ten-racks-away case works |
| 3 | The lab map, with row and rack on devices and a fiber label on cables | Yes |
| 4 | The `discover` driver method, observations, proposals, drift | Yes |
| 5 | AI suggestions and assistant answers | Yes |
| 6 | Layer 3 protection, and sharing of links between Layer 3 switches | Yes |

Phase 2 does not need issue #1768. A VLAN block limits a switch that is joined to a backbone,
and #1768 lets an operator limit any switch. When both exist, both apply.

Phases 1 and 2 solve the problem this document opens with. Discovery comes later because
it fills in a record that must exist first, and because it needs work in every driver.

---

# Part 2: Functional specification

Rule identifiers use the prefix `BB` while they are planned. "Refuses" means nothing is
written.

## 2.1 Ownership

| Service | New responsibility |
|---|---|
| cabling | Domains, attachments, link sharing, observations, proposals, path choice, the map data. It gains its first client to execution: the unreleased-row check (phase 1) and the join check (phase 2). |
| execution | Runs `discover` and its schedule, chooses the VLAN number from the block, refuses to configure a protected port |
| ai-orchestrator | Turns observations or pasted text into suggested proposals |
| inventory | Optional row and rack on a device |
| reservations | Shows an activation whose wiring was refused, and stages the event that tells its owner (BB-FAIL-1, built) |
| notifications | Tells the owner of a refused activation (BB-FAIL-1, built); tells admins about drift |
| frontend | Backbone pages, proposal review, lab map |

Why no new service: path finding, port claims, and fabric membership already live in
cabling and all three need these facts. A separate owner would mean a second network graph
to keep equal to the first, or an HTTP call inside every path search. Execution is the only
service that runs driver code. If discovery outgrows cabling, observations and proposals can
move out later, since nothing reads them during wiring.

## 2.2 Data

All tables are in the cabling schema. Device references are bare UUIDs checked over HTTP, as
everywhere else in HERD.

| Table | Fields |
|---|---|
| `connections` (new columns) | `sharing`: `exclusive` (default) or `shared`; `vlan_block`: ranges or null (phase 2); `fiber`: a label that groups channels on the map (phase 3) |
| `transport_domains` | `id`, `name` (unique), `kind`: `switched` or `routed`, `status`, `vlan_block`, `protected_prefixes`, `notes`, audit fields |
| `domain_attachments` | `id`, `domain_id`, `device_id`, `port`, `aggregate` (a label for port-channel members), `vlan_block` (null means the domain's), `health`, `last_agreed_at`, audit fields. One live attachment per `(device_id, port)`. |
| `fork_transport_hops` | `fork_id`, `edge_key`, `domain_id`, `switch_a_id`, `switch_b_id`. Unique on all five, with the two switches in sorted order. |
| `switch_observations` | `device_id`, `run_id`, `read_at`, `document`, `digest`. The newest ten per switch are kept. |
| `backbone_proposals` | `id`, `kind`, `payload`, `evidence`, `source`: `discovery`, `ai`, or `import`, `status`, `decided_by`, `decided_at` |

A VLAN block is a sorted list of ranges that do not overlap, each within 2 to 4094.

## 2.3 States

| Object | From | To | Caused by |
|---|---|---|---|
| Domain | (none) | `draft` | admin creates it |
| Domain | `draft` | `joining` | admin activates it (BB-DOM-2) |
| Domain | `joining` | `active` | the join check finds no clash (BB-DOM-9) |
| Domain | `joining` | `draft` | admin cancels |
| Domain | `active` | `retired` | admin retires it (BB-DOM-4) |
| Attachment health | `unverified` | `ok` | a read agrees |
| Attachment health | `unverified`, `ok` | `drifted` | two successive successful reads contradict it |
| Attachment health | `drifted` | `ok` | a read agrees, or an admin confirms it again |
| Proposal | `open` | `accepted`, `rejected` | admin decides |
| Proposal | `open` | `superseded` | newer evidence replaces it |

An attachment entered by hand starts `unverified` and is used normally. A lab whose drivers
cannot discover stays in that state and loses nothing.

## 2.4 Rules: shared links and path choice (phase 1)

- **BB-SHARE-1.** A port on a `shared` connection is never claimed, so any number of active
  forks may use it.
- **BB-SHARE-2.** A connection may be `shared` only when it lies on a chain of recorded cables that
  joins two Layer 2 switches and whose inner devices all have templates with no driver, such as
  patch panels. Every cable of the chain is made `shared` together. A cable to any other device,
  such as a server under test, is refused with 422, and so is a Layer 1 channel. The change is
  refused with 409 while execution holds a wiring row for a port of the chain that is not
  released. Links between Layer 3 switches follow in phase 6, with their protection.
- **BB-SHARE-3.** Existing connections stay `exclusive` at upgrade. The Connections page lists
  the switch-to-switch links that could be shared and changes them on one confirmation.
- **BB-SHARE-4.** A shared link cannot become `exclusive` while more than one active fork uses
  it. The refusal is 409 and lists the reservations.
- **BB-PATH-1.** At save and at activation, path choice skips an exclusive port held by another
  active fork and returns the shortest path that is left. When no path is left but one exists
  through held ports, the answer is today's 409 with its conflict list. Validation stays blind
  to claims, because claims exist only while a reservation is active and say nothing about a
  booking for next week.
- **BB-PATH-2.** A link that is already wired keeps its present path on every later save while
  that path is valid. A link is identified by its two devices and its chosen ports, not by its
  canvas edge id. A path is valid while every cable and attachment on it still exists. Health
  is not considered. A save never moves a live link to another trunk or channel.
- **BB-PATH-3.** Within one fork, links between different device pairs never share an exclusive
  cable that has a Layer 1 switch at either end. They may still share an exclusive cable
  between Layer 2 switches, as today, since one reservation has one VLAN there. Two links drawn
  between the same pair with no ports chosen still resolve to one wire (TOPO-FORK-17).
- **BB-PATH-4.** Among equal paths the choice is fixed by port name, so one database state
  always gives one answer.
- **BB-PATH-5.** The claim lock and check run after path choice as today. If another fork took
  a port in between, the whole transaction is rolled back, which frees its locks, and the save
  starts again from path choice, with the routing check repeated outside any lock. After three
  attempts it is refused with 409. A retry that only lost the version race still resolves
  nothing again (TOPO-FORK-24), with one exception: if the save that won wired one of the same
  links on another path, the losing save starts again from path choice, so it does not move that
  link.
- **BB-PATH-6.** A save also locks the ends of every shared link it adds, though it does not claim
  them, and one key for each domain and switch of every domain hop it adds. An admin change to a
  link's sharing, and the removal of an attachment, take the same keys in the same order before
  they count forks.
- **BB-FAIL-1.** When cabling refuses a fork at activation, the reservation carries a wiring
  status the owner can see, with a fixed reason, and the owner is notified. The sweep tries
  again when the refusal was a port claim, because claims end. The status is stored, so a
  restart does not lose it.

## 2.5 Rules: domains (phase 2)

- **BB-DOM-1.** Only admins create, change, or retire domains and attachments.
- **BB-DOM-2.** A `switched` domain is activated only with a VLAN block that is not empty and
  attachments on at least two switches. Each attachment must be on a Layer 2 switch, which is
  checked when it is created, so path search needs no call to inventory.
- **BB-DOM-3.** An attachment is refused with 409 when its port is an end of a recorded cable, or
  when execution still holds a wiring row for the port that is not released. An uplink recorded
  as a cable to a core switch, Layer 2 or Layer 3, is converted by deleting that cable first. Until
  that is done, an uplink recorded to a Layer 3 switch is still treated as a device port.
- **BB-DOM-4.** A domain is not retired while an active fork crosses it. An attachment is not
  removed when it is the last one on its switch and an active fork crosses the domain at that
  switch, or when an active domain would be left with fewer than two switches. The refusal is
  409 and lists any reservations.
- **BB-DOM-5.** A device or port that has an attachment cannot be deleted, and the port cannot
  be renamed, the same way a cabled one cannot today.
- **BB-DOM-6.** Path search treats an active `switched` domain as one hop between any two of its
  switches. A `routed` domain never carries a Layer 2 link.
- **BB-DOM-7.** A domain hop is stored in `fork_transport_hops`, never in `fork_connections`. It is
  reconciled in the same step as the fork's wires, including on a version-race retry. It claims
  no port and causes no driver call.
- **BB-DOM-8.** All switches attached to a `switched` domain that is `joining` or `active` belong to
  one fabric, whatever the health of their attachments, so no two live reservations on them are
  given the same VLAN number.
- **BB-DOM-9.** Activation joins the fabrics first and checks afterwards. In `joining`, new VLAN
  numbers are already unique across the joined fabric and come from their switches' blocks, but
  path search does not use the domain. Cabling then asks execution for the numbers that two live
  reservations hold in the joined fabric. With none, the domain becomes `active`. Otherwise it
  stays `joining`, the admin sees the reservations, and the check runs again. Live numbers
  outside the block are listed as a warning and do not hold activation back.
- **BB-DOM-10.** Execution answers that check while holding its VLAN allocation lock. Every
  allocation, after it takes the same lock, asks cabling once, in one batch read, for the current
  fabric of its own switches and of every switch that anchors a live allocation. Nothing cached
  before the lock is used. An allocation therefore either finishes before the check and is seen by
  it, or reads the joined fabric. Cabling commits `joining` first, holds no lock or transaction
  while it waits, and sends the switch set with the request, so execution does not call back.
- **BB-DOM-11.** Adding an attachment to an active domain runs the same check. Until it passes, the
  new attachment counts for the fabric and not for path search.
- **BB-DOM-12.** A periodic task in cabling repeats the check each minute, and an admin can ask for
  it. The move from `joining` to `active` is a compare-and-swap, so two replicas or an admin's
  cancel cannot be overwritten. It is cabling's first background task.

## 2.6 Rules: VLAN numbers (phase 2)

- **BB-VLAN-1.** The block of a switch is the intersection of the blocks of its own attachments and
  its own shared links. A switch with none of these has today's limit, 2 to 4094. Cabling answers
  it together with the fabric id, so the reconcile and both retry channels get it from the read
  they already make.
- **BB-VLAN-2.** An allocation takes a number that is in the block of every switch it will be
  defined on and that no other live reservation holds anywhere in the fabric. This applies also to
  a reservation that never leaves one switch, because a number outside the block could meet
  whatever the backbone already carries under it. A retry knows only the switches it adds to and
  uses their blocks.
- **BB-VLAN-3.** Where each VLAN names its own ports, a shared link needs a block that was created
  in advance, and the link form says so.
- **BB-VLAN-4.** A change that would leave one switch with an empty block is refused with 409.
  Two backbones with separate blocks may meet in one fabric, for example through a server cabled
  to both. Only a switch attached to both needs blocks that overlap.
- **BB-VLAN-5.** When no number fits, the memberships park `FAILED` with the reason
  `vlan_block_exhausted`. The retry tick tries again, since numbers come free as reservations
  end. When the blocks have no number in common at all, the reason is `no_common_vlan`. It is not
  retried automatically; after an admin widens a block, the manual retry works.
- **BB-VLAN-6.** A reservation that already holds a number can gain a switch whose block lacks it,
  through an edit or when the reconcile widens the definition scope after a retry. The additions on
  that switch park `FAILED` with the reason `vlan_not_carried`. Where the switch is only crossed and
  has no additions, HERD does not define the VLAN there, and the reservation's wiring status shows
  the same reason. Links that work are not touched. The owner is told that the link needs a new
  reservation.
- **BB-VLAN-7.** If the block cannot be read, nothing is allocated and the event is retried, the
  posture of WIRE-VLAN-6.
- **BB-VLAN-8.** Narrowing a block, or giving one to a shared link that had none, takes effect at
  once for new allocations. A live reservation keeps its number until it ends. The admin sees
  which reservations hold numbers outside the block, and the network team should not withdraw
  those before the list is empty.
- **BB-VLAN-9.** All four VLAN methods of a driver must find an existing VLAN by its number, whatever
  its name, and use it. The driver guide gains this duty. `drivers/srl_l2` is changed to meet it by
  finding the instance through the VLAN number on its subinterfaces.
- **BB-VLAN-10.** HERD defines the VLAN on the switches at the ends of the path and on inventory
  switches crossed by shared links, as today. It defines nothing inside a domain.

## 2.7 Rules: protected ports (phases 1 and 2)

- **BB-PROT-1.** A port is protected when it is an end of a `shared` connection (phase 1) or has an
  attachment (phase 2). A Layer 1 channel port is not protected, because HERD must cross-connect
  it.
- **BB-PROT-2.** A protected port is never a VLAN member of a reservation, whatever device is at the
  far end of its cable. This changes WIRE-L2-1, which decides by device type.
- **BB-PROT-3.** Execution refuses `connect_ports` and `add_to_vlan` on a protected port before any
  driver is loaded. This covers wiring, both retry channels, `POST /execute`, and a run retry.
- **BB-PROT-4.** `disconnect_ports` and `remove_from_vlan` on a protected port are allowed only to
  undo a row in HERD's own wiring ledger. `POST /execute` and a run retry are refused.
- **BB-PROT-5.** The check reads cabling and fails closed: with no answer, wiring is deferred and a
  manual run answers 503.
- **BB-PROT-6.** A protected port cannot be chosen as the end of a drawn link, and is shown as
  "backbone" in the port list.

Built in execution (phase 1): BB-PROT-2 to BB-PROT-5 hold for a port cabling reports as an
end of a `shared` connection. They now live as WIRE-PROT-1 to WIRE-PROT-7 and WIRE-L2-1 in
`docs/specs/provisioning-and-wiring.md` and as CFG-EXEC-19 to CFG-EXEC-21 in
`docs/specs/device-configuration.md`. Execution's service-to-service route "Rows not yet
released on a port" (2.13) is built as `POST /internal/wiring/unreleased-ports`
(WIRE-PROT-8, WIRE-PROT-9). Not built here: BB-PROT-1 (cabling decides what is protected),
the attachment half of BB-PROT-1 (phase 2), and BB-PROT-6.

## 2.8 Rules: discovery (phase 4)

- **BB-DISC-1.** `discover()` is an optional driver method for the three switch connection types.
  Existing packages stay valid. A switch whose driver lacks it shows "discovery not supported".
- **BB-DISC-2.** The method takes no arguments, must not change the device, and returns the
  document in section 2.9.
- **BB-DISC-3.** HERD cannot prove that a driver only reads. The driver guide therefore requires
  read commands only, HERD's own drivers carry a transcript test that fails on any other
  command, and the admin guide recommends a read-only account on the switch.
- **BB-DISC-4.** Execution owns the schedule, next to the health poller, and takes its list of
  switches from inventory the way the poller does. A switch that has never been read is due at
  once, which is how a new switch gets its first read without an event from inventory. An admin
  can also ask for a read. A switch has at most one read in progress.
- **BB-DISC-5.** Execution checks the document and sends it to cabling, which stores it and compares
  it with the record. Only the checked document is stored. Raw device output is neither stored nor
  returned.
- **BB-DISC-6.** A failed or partial read changes no health, makes no proposal, and leaves the
  previous observation in place.
- **BB-DISC-7.** A read never changes a domain, an attachment, or a connection. It updates
  attachment health and creates proposals.
- **BB-DISC-8.** Two switches joined through a Layer 1 cross-connect see each other as direct
  neighbors. A neighbor pair that a current HERD cross-connect explains is not proposed.
- **BB-DISC-9.** Two attachments are proposed as one domain when their switches report the same
  outside neighbor. The proposal says what was not proven: that a VLAN crosses from one to the
  other. The admin vouches for that.
- **BB-DISC-10.** A contradiction is a neighbor with a different identity, or a block number the
  port no longer carries. A neighbor that is merely missing counts only when the port is up.
- **BB-DISC-11.** Drift only informs. Admins are notified once for each change of health, the lab map
  marks the attachment, and validation shows a warning, which does not block, on a new link that
  would cross it. HERD goes on using the attachment until an admin changes the record. Live links
  are not touched.

## 2.9 The discovery document

| Key | Contents |
|---|---|
| `schema_version` | `1` |
| `system` | `name`, `chassis_id` |
| `neighbors` | list of `local_port`, `system_name`, `chassis_id`, `port`, `protocol` |
| `ports` | list of `name`, `mode` (`access`, `trunk`, `routed`), `carried_vlans` (ranges, such as `2-4094`), `aggregate`, `up` |
| `vlans` | list of `id`, `name` |
| `interfaces` | list of `name`, `addresses`, `vrf` |
| `cross_connects` | Layer 1 only: list of `port_a`, `port_b` |
| `complete` | `false` when any part could not be read |

A list holds at most 4,096 entries, the whole document at most 1 MiB, and a string at most
255 characters. An unknown key is dropped. A document of the wrong shape counts as a failed
read. Names in it come from equipment HERD may not own, so they are shown as plain text and
never interpreted.

## 2.10 Rules: AI (phase 5)

- **BB-AI-1.** A suggestion is stored as a proposal with `source` `ai` and goes through the same
  review as any other. No AI route or tool can accept a proposal.
- **BB-AI-2.** The model receives observation documents, inventory names, and text the admin
  pasted. It never receives credentials or device configurations.
- **BB-AI-3.** Text from devices and pasted text is passed as data. A suggestion that names a
  device or port absent from the input is dropped.
- **BB-AI-4.** With AI off, the suggest action is hidden and everything else works.
- **BB-AI-5.** The assistant answers questions about routes from confirmed records only, and
  within the caller's device visibility.

## 2.11 Rules: Layer 3 (phase 6)

- **BB-L3-1.** A reservation route is refused when its destination equals or lies inside a
  protected prefix of a domain its switch is attached to.
- **BB-L3-2.** A reservation route is refused when its interface is a protected port. Links between
  Layer 3 switches may be `shared` once this rule is in place.
- **BB-L3-3.** Both are reported by validation with their own reason and checked again by
  execution before the driver call.

## 2.12 Rules: the map and visibility (phase 3)

- **BB-MAP-1.** The lab map is admin only in this version.
- **BB-MAP-2.** For a user, a route across a domain shows one hop with the domain's name.
  Switches the user cannot see are hidden, as hidden transit devices are today
  (TOPO-PATH-9).
- **BB-MAP-3.** The map marks each link as confirmed, not verified, or drifted, in words as well
  as color.
- **BB-MAP-4.** The map only displays. Changes are made on the domain and proposal pages.

## 2.13 API surface

| Method | Path | Who | Phase |
|---|---|---|---|
| GET, POST | `/api/cabling/transport-domains` | admin | 2 |
| GET, PUT | `/api/cabling/transport-domains/{id}` | admin | 2 |
| POST | `/api/cabling/transport-domains/{id}/activate`, `.../cancel`, `.../retire` | admin | 2 |
| POST | `/api/cabling/transport-domains/{id}/attachments` | admin | 2 |
| DELETE | `/api/cabling/transport-domains/{id}/attachments/{attachment_id}` | admin | 2 |
| GET | `/api/cabling/lab-map` | admin | 3 |
| POST | `/api/execution/discovery/{device_id}` | admin | 4 |
| GET | `/api/cabling/backbone-proposals` | admin | 4 |
| POST | `/api/cabling/backbone-proposals/{id}/accept`, `.../reject` | admin | 4 |

Connection create and update gain `sharing` in phase 1 and `vlan_block` in phase 2.

| Service-to-service route | Served by | Called by | Phase |
|---|---|---|---|
| Protected ports of a device | cabling | execution | 1 |
| Fabric read, which gains the switch's block and a batch form | cabling | execution | 2 |
| Join check: numbers held twice among a set of switches | execution | cabling | 2 |
| Rows not yet released on a port | execution | cabling | 1 |
| Store an observation | cabling | execution | 4 |

The existing `POST /execute/internal` accepts only `configure` and stays that way.

## 2.14 When something fails

| Failure | Result |
|---|---|
| Cabling unreachable during allocation or the protected-port check | Fail closed: nothing is driven, and the work is retried |
| Execution unreachable during a join check | The domain stays `joining` and the check runs again |
| Execution unreachable while a port is being shared or attached | The change is refused with 503 |
| Switch unreachable during discovery | Nothing changes; the failed read is listed on the switch |
| AI provider unreachable | The suggest action answers 503; nothing else is affected |
| The backbone drops the VLAN although the record says it is carried | HERD cannot see this. Wiring reports success and traffic does not pass. See risk 1. |

## 2.15 Configuration

| Setting | Default | Effect |
|---|---|---|
| `DISCOVERY_INTERVAL_SECONDS` (execution) | `86400` | Time between scheduled reads of a switch; `0` turns off the schedule and the first read, and leaves the admin's button |
| `DISCOVERY_MAX_CONCURRENT` (execution) | `4` | Switches read at the same time |
| `EXECUTION_SERVICE_URL` (cabling) | the compose address | Where cabling sends the join check and the unreleased-row check (phase 1) |

## 2.16 Test plan

| Level | What it proves |
|---|---|
| Unit | Block arithmetic, two backbones with separate blocks in one fabric, path choice with held ports, document checks, proposal matching, BB-DISC-8 |
| Functional | Each refusal above with its exact status and body, through the service API |
| Integration | Two switches joined only by a domain: one VLAN, two joins, and no call that names an attachment port. Twenty reservations on one domain hold twenty numbers. |
| Stress and load | Path choice on a graph of 200 switches and 5,000 cables; 50 activations at once on one domain |
| Browser | Describe a domain by hand, wire across it, review a proposal, read the map |

These races need real PostgreSQL: two forks and the last free channel (BB-PATH-5), a save
against a sharing change or an attachment removal (BB-PATH-6), and an allocation against a join
check (BB-DOM-10).

`mock_l1`, `mock_l2`, and `mock_l3` gain a `discover` that answers from device fields.
The SR Linux lab node proves one real driver.

## 2.17 Rules in today's specifications that change

- Topology: TOPO-CLAIM-1, TOPO-FABRIC-1, TOPO-FORK-15, TOPO-FORK-24, TOPO-VAL-4, which counts a
  domain as a path, and TOPO-VAL-5, since a save looks at claims and validation does not. Path
  order becomes a rule (BB-PATH-4); today it is database order.
- Wiring: WIRE-L2-1, WIRE-VLAN-1, WIRE-VLAN-2, WIRE-VLAN-3, WIRE-VLAN-6, and WIRE-VLAN-10.
- Reservations: RES-FORK-2.
- Inventory: INV-PORT-8, INV-PORT-10, and INV-DEL-4, which also refuse for an attachment.

## 2.18 Risks and open questions

1. **A wrong record looks like success.** If the network team drops a VLAN from the backbone,
   HERD reports the link as wired. The same is true of a shared link. Discovery sees only the
   edge switches. A later feature could check that a device's address is learned at the far
   switch.
2. **Booking does not hold a channel.** Port claims are taken at activation. A booking for next
   week can be accepted and then find no free Layer 1 channel. BB-FAIL-1 makes that visible. It
   does not prevent it. Preventing it needs claims that cover a time window, which is a design
   of its own.
3. **Session limits.** Some switches allow few login sessions, so a scheduled read could
   compete with wiring. Phase 4 has to measure this, and the schedule ships off if it does.
4. **The block is a ceiling.** Every reservation that uses a Layer 2 switch on a backbone takes one
   number from its block, also when it stays on that switch. A block of 100 numbers allows 100
   such reservations at a time. A switch attached to two backbones needs blocks that overlap.
   One reservation holds one number in a fabric, so it cannot use Layer 2 switches on two
   backbones of the same fabric whose blocks do not overlap.
5. **A cable added later is not checked.** Recording an ordinary cable can join two fabrics that
   hold the same number. That is a limit by decision today (`vlan_service.py`), and this work
   leaves it. The join check could cover it later.
6. **Where existing lab records live.** Labs that keep cabling in NetBox or a spreadsheet will
   want an import. The `import` proposal source is reserved for it, and no format is chosen.
7. **A patch panel is one device to the walk.** HERD records no pairing between a panel's
   front and rear ports, so phase 1's chain is every cable a walk reaches through driverless
   devices. On a panel that also carries a server no trunk can be shared, and trunks through
   one panel change together. Recording a panel's port pairs on its template, used by both
   pathfinding and the walk, would make a chain a simple path.
8. **A driver change is not seen.** Inventory owns templates, and cabling is not told when a
   device gains or loses a driver, so a stored `shared` value is never judged again. The
   worst case is a panel that gains a Layer 1 driver: its shared cables' ends stay unclaimed
   and protected, so two reservations may plan through one channel; once execution refuses
   to cross-connect a protected port (BB-PROT-3), their links fail to wire rather than
   cross. Making the chain exclusive restores it.
9. **BB-PATH-3 places links in canvas order.** One link at a time, kept links first, so a
   link can be left with no path when another order would have given every link one.

## Alternatives considered

- **A thirteenth microservice.** See section 2.1.
- **The existing network element objects (ADR 0012).** They belong to one topology and are
  decoration by decision. A backbone belongs to the lab.
- **Recording every core switch and cable.** Exact, but it needs inventory, drivers, and
  credentials for equipment the network team will not hand over.
- **Letting HERD configure the uplinks.** Simplest for the network team on the platforms where
  each VLAN names its ports. One wrong command on an uplink can cut off a row of racks. The
  owner ruled it out (D2).
