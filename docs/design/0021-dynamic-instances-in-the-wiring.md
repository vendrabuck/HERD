# Decision: Dynamic Instances in the Wiring, and in a Running Reservation

Status: Accepted 2027-01-02. Built so far: inventory's part of slice 1 (#2653), which no page and
no other service uses yet, so no machine can be connected. The owner decided D1 to D14 that day,
each as recommended. "What this record adds to the decisions" lists what the owner was not asked. Which of
three lab setups the first real hypervisor has is not answered yet, and the text keeps all three
open. No code in this document. Issues: #2653 (connecting instances) and #2655 (a running
reservation takes more of them).

The statements about today describe main at `c0695f66a`. READ means the code or the specification
was read. RAN means it was run on that commit, on PostgreSQL 16, with the cabling and inventory
services, execution's own functions, and the mock drivers of `drivers/`. No hypervisor, no
browser, and no message broker was used. A rule id names a rule of a document under `docs/specs/`,
which is the living source.

## Words used here

| Word | Meaning |
|---|---|
| Machine | A dynamic instance: what a recipe creates for one reservation, and its device in inventory |
| Card | A network card of a machine. In HERD it is a port of the machine's device |
| Host | The hypervisor seen as a switch: the virtual bridge its machines are plugged into |
| Uplink | A real network port of the hypervisor, cabled to a Layer 2 switch of the lab. A port cabled to a firewall is a spare port and no uplink |
| Line | What a person draws in the editor |
| Link | What exists on the equipment because of a line |

## Context

### What the owner asked for

"So let's say you've created your Windows server or client, and now you want to connect it to a
firewall. Well, you would be unable to because the device doesn't show up." And, asked whether "or
add more" meant a running reservation: "it meant adding more machines to that reservation."

So there are two wishes:

- **(A)** A created machine can be connected, to a physical device and to another machine, from
  the reservation's topology, and the connection really exists.
- **(B)** A running reservation can take more machines.

### What exists today

| Subject | Today | Source |
|---|---|---|
| How a machine becomes a device | Execution runs the recipe (`login`, `create_instance`, `logout`), then inventory stores a device of type `CLOUD`, and the reservation becomes `ACTIVE` once every machine exists | DYN-CREATE-14, DYN-CREATE-21, DYN-CREATE-25; RAN |
| Its ports | None. Inventory's internal create makes a bare device row. An administrator can add a port by hand afterwards | `create_dynamic_instance_device`; RAN |
| In the topology | Each machine is drawn in the reservation's fork, by name. A save whose canvas lacks one is refused, and no Commit takes one off | TOPO-INST-1 to TOPO-INST-7; RAN for the save |
| A line to a machine | The editor offers none: the node says "No ports" and has no connection point, and "Connect selected" says that instances have no ports. Cabling stores such a line when the API sends one, and builds nothing for it, because the machine has no cable | TOPO-INST-6, TOPO-FORK-18; READ |
| Its end | `destroy_instance`, then the device is deleted, ports included. Cabling is not asked, so a cable recorded on the machine stays behind | DYN-DESTROY-6, INV-DEL-9; RAN |
| What a recipe can do | Five steps: `login`, `logout`, `create_instance`, `destroy_instance`, `status`. None connects anything | DYN-CONTRACT-1; READ |
| More machines in a running reservation | Not possible. The edit body has no such field | DYN-REQ-3; READ |
| The physical and cloud rule | The booked devices share one type. Machines are left out of that judgment, so a reservation may hold physical devices and machines; that mix is intended | RES-CREATE-10, DYN-REQ-6, RES-PATCH-6; READ |
| The lab backbone (ADR 0019) | It does not speak of machines. Two of its decisions matter here: HERD never changes an uplink between switches, and a cable marked `shared` may carry many reservations (built). VLAN blocks are not built | BB-PROT-2, BB-SHARE-1, BB-VLAN-1; READ |
| A device that is made for hours and has wiring rows | ADR 0018 left it open. When a reservation ends, the wiring is removed first and the machines after it, which is the right order | WIRE-DISPATCH-3; RAN |

### The finding this record rests on

HERD already drives everything wish (A) needs, if the hypervisor is described to it as what it is:
a Layer 2 switch whose machines are plugged into it. The unchanged wiring code was given a host of
connection type `Layer 2 Switch`, one cable from a machine's card to the host, and the host's
uplink to a lab switch as a `shared` cable. RAN:

| The line | What the save resolved | What execution asked of the drivers |
|---|---|---|
| Machine to firewall, through a lab switch | Machine to host, host to switch, switch to firewall | `create_vlan` on host and switch; `add_to_vlan` for the card on the host and for the firewall's port on the switch; nothing on the uplink |
| Machine to firewall, cabled straight to a spare port of the hypervisor | Machine to host, host to firewall | `create_vlan` on the host; `add_to_vlan` on the host for the card and for that port |
| The same through a Layer 1 switch | Machine to host, host to matrix switch, matrix switch to firewall | `connect_ports` on the matrix switch, then as in the row above |
| Two machines on one hypervisor | Machine to host, host to machine | `create_vlan` on the host; `add_to_vlan` on the host for both cards |
| Two machines on two hypervisors | Machine to host, host to switch, switch to host, host to machine | `create_vlan` on all three; `add_to_vlan` for the card on each host |

In each case the ledger held one row for each joined port, all on one VLAN number, and taking the
line off removed the ports and then the VLAN. A removal the host refused was finished by the retry
after the machine, its device, and its cable were gone. So a link of a machine gets the ledger,
the retries, the wiring status, and the teardown that links between physical devices have.

Missing are the machine's ports, its cable to the host, the editor's permission, the host's
driver, and the rules below that keep a machine's short life from disturbing the rest.

### What today's code gets wrong for a machine

| What happens today | Source | What follows here |
|---|---|---|
| A new machine is in the group `No Pool`, and its host is usually in a lab's group. The ordinary route refuses a cable between two devices that share no group | TOPO-BOUND-1, INV-DYN-6; RAN | HERD makes a machine's cable over a route of its own (D2) |
| A fabric's id is computed from all its members, so each machine made or removed changes it. One pass that read two ids around such a change gave one reservation two allocations in one fabric | TOPO-FABRIC-1; RAN | One pass judges all its switches by one answer, or a machine's cable is left out of the id (DIW-10) |
| A host with two uplinks is a way through: a line between two servers on two lab switches was built through the hypervisor, also beside a core switch that offered an equally long path | TOPO-PCHOICE-1; RAN | DIW-12 |
| An administrator can delete the cable of a live machine | TOPO-CONN-11; RAN | DIW-9 |
| Execution records a machine's device only in the last step of its create. When a create stops before that step and the reservation ends, the device stays in inventory | `mark_active`; RAN | The device is recorded before the cables are made (DIW-3) |
| Removing a machine destroys it on `reservation.updated`, before the event that releases its links | DYN-DESTROY-2, WIRE-DISPATCH-2; RAN | D13 |

### Two limits of today's wiring

1. **One reservation has one VLAN number in one fabric** (WIRE-VLAN-1). A reservation with a
   client on the firewall's inside port and a server on its outside port puts all four ports in
   one VLAN. RAN: 4 ports, 1 number. The client then reaches the server without passing the
   firewall. This is so for physical devices too, wherever a Layer 2 switch is crossed. D6.
2. **HERD asks for tagged frames on every port** (RAN). A switch driver that honors it, as
   `drivers/srl_l2` does, sends the firewall frames marked with the VLAN number. A firewall port
   with a plain address, or a Windows machine, does not expect a mark. D5.

## Decisions

| # | Question | Decided |
|---|---|---|
| D1 | Where do a machine's ports come from? | A: the recipe says what it made |
| D2 | What is such a port in HERD? | A: an ordinary port, with a cable HERD makes and removes itself |
| D3 | How does a machine reach a physical device? | A: the hypervisor is a Layer 2 switch in HERD's wiring |
| D4 | How do two machines reach each other? | A: the same way |
| D5 | Plain or marked frames at the end of a link? | B: a setting on the cable |
| D6 | One network for the whole reservation, or one for each line? | A first, B later |
| D7 | What of the physical and cloud rule is relaxed? | A: it is relaxed for machines HERD made, and for nothing else |
| D8 | What does the editor say until then? | A: it refuses the line and says why |
| D9 | From where are machines added to a running reservation? | A: the editor and Edit Resources, the editor first |
| D10 | What is the reservation's status meanwhile? | B: it stays `ACTIVE`; each machine has its own state |
| D11 | What does a failed or late machine do? | A: it fails alone |
| D12 | Who may add, and how many? | A: whoever may edit the reservation, 50 live machines at most |
| D13 | In which order is a machine taken off? | B: links first, always |
| D14 | What about a recipe that reports no cards? | B: it goes on working, and its machines cannot be connected |

Connecting a machine (slice 1) is built before adding machines to a running reservation (slice 2).

### D1. The recipe says what it made

`create_instance` may answer a list `ports` beside `field_data`. Each entry has the card's name
("net1") and the name the host's driver knows the card by. How many cards, and of what kind, is
asked through ordinary fields of the template, as the image and the memory are today. The list is
judged as strictly as `field_data` is (DYN-RESULT-5): a list that is there and cannot be used (a
name twice, no name, a name too long) is a failed create. Today the key is ignored.

Not taken:

- **B, the template gives a number of cards.** HERD could show a card the recipe never made.
- **C, an administrator adds the ports by hand.** That is work for every machine, every time.

### D2. An ordinary port, with a cable HERD makes and removes

The port is stored with the machine's device, in the same transaction. Inventory needs a port
template for every port (INV-PORT-3), and the dynamic template names the one to use. The cable
runs from the card to the host and lives as long as the machine. It carries a mark that HERD made
it, so the Connections page can leave it out and nobody deletes it by hand.

HERD makes and removes it over an internal route of cabling. That route does not ask the
device-group boundary, since the machine is in no lab's group, and a repeated request finds the
cable that is there. It is cabling's first route that writes a cable for a service.

Not taken:

- **B, a port with no cable.** Every reader of the cable graph would learn a second kind of edge.
- **C, only a name on the canvas.** The server could not check it, and the wiring would not see
  it.

### D3. The hypervisor is a Layer 2 switch in HERD's wiring

It gets a device in inventory with a driver of type `Layer 2 Switch`, and the hypervisor's
registration names that device. A line becomes a VLAN: the lab switch puts the firewall's port in
it, and the host's driver puts the machine's card in it.

What an administrator does once: register the host's driver and device, name that device on the
hypervisor, record the uplink as a cable, and share that cable. A new cable is `exclusive` and
carries one reservation at a time until it is shared.

What it costs:

- Two packages for one hypervisor, and a credential in two places: the hypervisor's secret, and
  the host device's own fields. The second can have fewer rights, since it only changes cards. One
  package for both roles can come later and changes nothing else here.
- The uplink needs care. HERD never changes it (ADR 0019, D2), and it chooses any number from 2 to
  4094. The lab switch's port must carry them, or the settings of #1768, not built yet, must limit
  HERD to those it carries. A wrong setting looks like success (ADR 0019, risk 1).

**What the host's driver must do.** HERD cannot check these:

- a card is created joined to nothing, and a card that left its VLAN is joined to nothing again;
- a removal touches only the VLAN it names (WIRE-L2-3), and succeeds for a card that no longer
  exists. `docs/DRIVERS.md` asks for success when a port is not in the VLAN, and does not speak of
  a port that is gone, so slice 1 adds that;
- each call ends within `EXECUTION_TIMEOUT_SECONDS`, 30 seconds by default, and not within the 300
  a recipe step has;
- it honors `untagged` (D5).

**The three setups a lab can have.** Which one the first real hypervisor has is not answered. HERD
cannot make the first meter of cable, so one of these has to be true, and nothing in the slices
depends on which:

1. The hypervisor has an uplink cabled to a switch that HERD drives, the firewall is cabled to
   such a switch too, and the uplink's port on the switch carries the VLAN numbers HERD uses.
2. The hypervisor has a spare network port cabled to the firewall, straight or through a Layer 1
   switch. No Layer 2 lab switch is needed, but the host's driver must be able to join a real port
   to the machine's network.
3. The firewall is itself a virtual machine on the same hypervisor. Nothing has to be cabled. One
   that HERD made needs nothing more. One that was registered by hand needs its port and its cable
   to the host recorded by an administrator.

Not taken:

- **B, two new recipe steps, `attach_port` and `detach_port`.** They would need a ledger, retries,
  a freeze, and claims of their own, or the recipe taught to the existing ones as a kind of
  switch.
- **C, a network prepared in advance.** Nobody could choose what is connected to what.
- **D, one spare uplink lent to each machine.** Each connected machine would use up a real port.

### D4. Two machines reach each other the same way

Two machines on one hypervisor need no uplink. Two on different hypervisors need both uplinks
cabled to switches that are joined.

Not taken:

- **B, one private network for each reservation.** It gives every machine the same network whether
  it is wanted or not, and needs a recipe step that does not exist.
- **C, not now.** It would cost work, since D4 comes with D3.

### D5. Plain or marked frames is a setting on the cable

A cable says whether the device at its end gets marked frames, as today, or plain ones. HERD
passes it to the driver, whose `add_to_vlan` already takes `untagged` (`docs/DRIVERS.md`). The
cable of a machine's card is always plain. Existing cables stay marked. The setting serves
physical devices as much as machines.

Execution learns the setting with the fork's hops, where it is absent today. A port that is joined
is not driven again, so the setting cannot be changed while a wiring row still holds an end of the
cable; ADR 0019 refuses a change of sharing in the same way (TOPO-SHARE-4). A `shared` cable has
no such setting, since HERD never joins its ends to a VLAN.

Not taken:

- **A, marked everywhere.** Both ends could be in one VLAN and still not understand each other.
- **C, plain everywhere.** It would change every live lab.

### D6. One network for a reservation first, one for each group of lines later

First, all lines of a reservation share one network, as today, and the editor says so when a
second line would share the VLAN with the first. Later, each group of joined lines gets its own: a
client on the firewall's inside and a server on its outside are then two networks. Two lines that
end on the same port, or on the same VLAN segment drawn in the topology, are one.

B was not taken as the first step because it changes how numbers are given out (WIRE-VLAN-1) for
every reservation and is as large as the first slice. Until it is built, a reservation cannot test
a firewall between two machines: both sides are in one network.

### D7. The physical and cloud rule is relaxed for machines HERD made

The rule protects one thing: a cloud device has no place in the lab's cabling, so a line from it
to a physical device would promise a link nobody can make. A machine whose card has a cable to its
host does have a place there.

- A line may end on a machine HERD made when that machine has a port, whatever the other end is.
- Edit Resources offers physical devices to a reservation that holds only machines. The server
  already takes such an edit (RES-PATCH-6). The page does not offer it.
- A cloud device somebody registered by hand is refused as today, and so is a booking that mixes
  the two types.

A machine is known by the request id on its device (INV-DYN-11), so the test is exact. Nothing
else enforces the rule in a way that has to change: the databases hold the type and no constraint
on it, and the AI's generation judges only the devices it proposes. A reservation that began with
machines alone keeps the type `CLOUD`, also when a firewall joins it, and the utilization report
counts it there.

Not taken:

- **B, machines stored as `PHYSICAL`.** Reports and labels would say something false.
- **C, no rule.** Nothing asks for that.

### D8. Until a machine can be connected, the editor refuses the line and says why

The sentence is "`<name>` has no network port HERD can connect.", the same for a drag and for
"Connect selected". Most of this is on main since #2657 (TOPO-INST-6). Missing are the machine's
name in the sentence, and a word when a drag ends on a machine (by the drawing library's rule for
a closed connection point; not tried in a browser). The sentence stays true later for a machine
whose recipe reports no cards (D14).

Not taken:

- **B, draw the line and mark it "not wired".** A drawn line looks like a link.
- **C, as it was.** The sentence was about topology types.

### D9. Machines are added from the editor and from Edit Resources

Both use one new route that adds requests to a running reservation. The editor comes first: a
person drops the dynamic template and sets the count, as before a booking, and Commit asks for the
machines, as it already books a device that was newly drawn (TOPO-UIFORK-2). A line to a new
machine can be drawn once the machine is there, not before.

Not taken: B, the editor only, and C, Edit Resources only. The wish begins in the topology, and
Edit Resources is where a machine is given up.

### D10. The reservation stays `ACTIVE`, and each machine has a state of its own

The states of a request are `requested`, `creating`, `ready`, `failed`, `removing`, and `removed`.
Reservations stores them. Execution's ledger stays the record of what exists on the hypervisor.

What follows from today's code:

- Execution acts on `provision_requested` only while the reservation is `PENDING_PROVISION`, and
  one answer covers all its machines. An added machine needs an event of its own and an answer of
  its own.
- Attaching a machine changes the device set of a running reservation. It takes the locks of a
  booking writer (RES-CONFLICT-4, RES-PATCH-15) and tells cabling the new number of the set before
  it commits (RES-FORK-27). While cabling does not answer, the machine is not attached, and the
  step is tried again.
- A save that lacks a machine the reservation holds is refused (TOPO-INST-7; RAN). An editor that
  was open when a machine arrived would meet that refusal at its next Commit. The open page
  therefore takes the new machine in by itself, and nobody loses an edit.

DYN-REQ-3 is rewritten: requests may be added while the reservation runs, and none is ever changed
into another. While a machine is made, the editor draws a placeholder that says "Being created",
from the request's state. It is never stored in the topology.

One cost does not go away. Execution handles one reservation event at a time, by decision (#1345),
so a Commit that is sent while a machine is being made is wired after the machine is done.

Not taken:

- **A, back to `PENDING_PROVISION`.** The topology could not be edited meanwhile, and the timeout
  that ends a stuck booking would end the running one (RES-SWEEP-6).
- **C, a second reservation beside the first.** A line cannot join devices of two reservations.

### D11. A machine that fails, or comes late, fails alone

The reservation runs on. What was half made is destroyed by the keyed destroy. The machine shows
"Could not be created" with HERD's fixed reason, and the person can add another or dismiss it.

The clock starts when execution begins on that machine, not when it was asked for, and running out
fails that machine only. The same report of progress is what #2584 needs for the first booking,
which keeps today's rule: one failed machine fails a booking that never ran.

Today a create that ends in a dead letter destroys nothing and waits for `reservation.failed`
(DYN-DLQ-4), and a create that is refused or skipped answers nothing (DYN-CREATE-26). For an added
machine neither will do: every request gets one answer, and a failed one gets its own destroy.

Not taken: B, the reservation fails, which would end work that runs, and C, the person is asked,
since nobody may be there.

### D12. Whoever may edit the reservation may add, up to 50 live machines

That is the owner and administrators. The template must be one the owner may book, also when an
administrator adds it, as for devices (RES-PATCH-7). Inventory cannot answer that question for
another person today, so it gets a route for it. At most 50 machines at a time in one reservation,
today's number for a booking. A machine counts from the request until it failed or is gone.

HERD knows nothing of a hypervisor's free memory. When it is full, the recipe fails and D11
applies.

Not taken:

- **B, also a limit for each hypervisor.** It is worth having once several people share one, and
  can be added without changing anything else.
- **C, administrators only.**

### D13. Links first, always

The order is: the card and the far port leave the VLAN, the machine is destroyed, its cables are
removed, its device is deleted. At the end of a reservation the links go first already. When one
machine is taken off a running reservation, today's order is the other way round.

Turning two events round is not enough. A wiring event that is refused is tried again after a
delay, and the consumer goes on with the next event meanwhile (WIRE-CONSUME-10). A machine with no
line gets no wiring event at all. So the destroy waits for a fact and not for an event: execution
has applied the fork version in which the machine's lines are gone. What waits is written down and
looked at again, so a stop in between loses nothing.

**When a step fails.** A link that cannot be removed stays owed and is tried again
(WIRE-TEARDOWN-4). It does not hold up the destroy: the host's driver must answer success for a
card that no longer exists (D3), so the owed removal can still finish (RAN with a mock that does).
A machine that cannot be destroyed keeps its ledger row, its cables, and its device. #2585 asks for
the page and the retry, and that retry must do the same steps in the same order.

Taking a machine off stays an act of its own, in Edit Resources, which then asks first and names
the machine. Today it does not ask (READ). A Commit never takes one off (TOPO-INST-4).

Not taken: A, the machine first. RAN with a pass between the two steps: it left a failed row,
"recorded hop unresolvable", and the firewall's port still in the VLAN, until the next pass
settled both.

### D14. A recipe that reports no cards goes on working

Its machines have no ports, and the editor says so with D8's sentence. A machine on a hypervisor
that names no host gets its ports and no cable, and the editor says "The hypervisor of `<name>` is
not connected to the lab in HERD".

Not taken:

- **A, refused at upload.** It would stop every recipe in use today, and HERD cannot see at upload
  what `create_instance` will answer.
- **C, one invented port.** It shows a card nobody made.

## What this record adds to the decisions

The owner was not asked about these. They follow from the decisions and from what was run, and the
owner may change them.

1. **A hypervisor is no way through** (DIW-12). A line goes through a hypervisor only when one of
   its two ends is cabled to that hypervisor. Otherwise a line between two physical devices could
   depend on a hypervisor that has nothing to do with it. A firewall on a hypervisor's spare port,
   or one that is a virtual machine registered by hand (D3, setups 2 and 3), is reached on that
   port only through the hypervisor, so a line from a lab device to it is built, as today (RAN).
2. **A request nobody began is asked for again, and fails after a second limit.** D11's clock
   starts when execution begins. A request whose event was lost would never begin, and so never
   end. The second limit counts only time in which execution reports nothing of any other machine.
   Execution makes one machine at a time, so a request that waits behind others is late for no
   fault of its own, and by D11 that wait does not count.
3. **A machine is made only for a request that reservations holds** (DIW-7). Today the event is
   checked against the reservation's status alone, a stated limit of
   `docs/specs/dynamic-resources.md`. That status lasts minutes for a booking and days for a
   running reservation.
4. **The order of D13 is part of slice 1**, not of a later slice, because from slice 1 on a
   machine has links.
5. **The route for a machine's cable does not ask the device-group boundary** (D2). Only HERD's own
   services can call it, and only for a machine and the host its hypervisor names.
6. **The plain or marked setting is refused a change while a wiring row holds an end of the cable**
   (D5). The other way is to drive the port again with the new setting.

## The invariants

They hold whatever a slice builds. Each is one sentence, with the other direction where it has
one.

| # | Invariant | The other direction |
|---|---|---|
| DIW-1 | No port is shown on a machine that the recipe did not report. | No port the recipe reported is left out without a word. |
| DIW-2 | No link is shown as made unless the driver of each end said so. | No card is joined to anything without a line that asks for it. |
| DIW-3 | Nothing of a machine outlives its reservation unseen: wherever a create or a removal stops, what may exist is recorded, its device included, and can be retried. | Nothing of a machine is removed while its reservation holds it, unless a person took it off. |
| DIW-4 | A Commit, a restore, or a draft never destroys a machine. | A machine a person took off is destroyed, whatever the canvas draws. |
| DIW-5 | An added machine that fails or is late never ends a running reservation and never changes its links. | The end of the reservation always ends its added machines, those being made included. |
| DIW-6 | Links go before the machine, the machine before its cables, and the cables before its device. A link whose removal was tried and refused stays recorded as owed and holds up none of them. | On the way up, the device and its cables exist before a line can use them. |
| DIW-7 | One request makes at most one machine, however often its event arrives, and only a request that reservations holds makes one. | One machine belongs to exactly one request of one reservation. |
| DIW-8 | HERD never changes the hypervisor's uplink, or the lab switch port it is cabled to, when that cable is `shared`. | An uplink whose cable is not `shared` serves one reservation at a time. |
| DIW-9 | A cable HERD made for a machine is removed only by HERD. | HERD removes no cable a person recorded. |
| DIW-10 | A machine made or removed does not change which switches HERD takes to be joined, also for a pass that runs meanwhile. | A cable between switches still does. |
| DIW-11 | A cloud device that HERD did not make is never joined to a physical device. | A machine with a port is never refused for its type alone. |
| DIW-12 | No line goes through a hypervisor unless one of its ends is cabled to it. | A line with an end that is cabled to a hypervisor is not refused for going through it, and the line of a machine always goes through the machine's own host. |

## Slices

Each slice is useful alone and ships with its tests, its rules, and its manual page. Everything is
built and gated on the mock drivers first. A real hypervisor comes after that, and slice 1 is not
called done for one before a real card has passed real traffic.

| Slice | Contents | Decisions | Needs |
|---|---|---|---|
| 0 | The editor names the machine it refuses a line to, also for a drag | D8 | Nothing |
| 1 | A created machine is connected, and is taken off links first | D1 to D7, D13, D14 | Nothing |
| 2 | A running reservation takes more machines: the editor, then Edit Resources | D9 to D12 | Slice 1, by the owner's order |
| 3 | An administrator sees what is left of a machine and retries it (#2585) | D13 | Slice 1 |
| 4 | One network for each group of lines | D6 B | Slice 1, and a short design note of its own |

### Slice 1

A person books a machine, opens the running reservation's topology, adds the firewall, draws a
line from the machine's card to the firewall's port, and commits. Two machines come with it, on
one hypervisor or on two (D4).

New: the recipe's optional `ports`; the port template a dynamic template names; ports stored with
the machine's device; the cable from card to host; the field on the hypervisor that names its
host; the plain or marked setting; the relaxed refusal; the two rules for the cable graph (DIW-10,
DIW-12); the order of D13. Not new: port claims, VLAN numbers, the ledger, the retries, and the
Wiring tab.

For the mock lab, `drivers/mock_hypervisor` reports the cards a template field asks for, and a
field makes it report a bad list. `drivers/mock_l2` serves as the host's driver (RAN).

### Slice 2

The mock needs nothing new: its sleep and its failures exist. It gives #2584 its report of
progress, and #2587 (a recipe can say that a failure is final) shortens the wait for a failed
machine.

### Slice 3

The page and the retry of #2585, for the steps of D13 in their order.

### Slice 4

What makes two lines one network, and what becomes of live reservations at the upgrade, needs a
note first. Then it changes how numbers are given out for every reservation.

## What this does not decide

- Which of the three lab setups of D3 the first real hypervisor has.
- How D6 B tells one group of lines from another, and what it does with live reservations.
- How a real hypervisor's Layer 2 driver does its duty (D3). Such a driver is outside this
  repository.
- How a person logs in to a machine (#2583), and the link to its page (#2582).
- Parameters at booking, such as memory or the number of cards. A template has fixed values today.
- Addresses inside the machine: HERD joins the card and sets no address.
- A reservation's own trunk ports: one port that carries several marked VLANs. D5 is a fact about
  a cable, set by an administrator.
- Layer 1 and Layer 3 for machines. A card is never cross-connected, and a machine that routes is
  not a switch in HERD's sense.
- Changing a machine's cards after it was made, moving it to another hypervisor, or keeping it
  after the reservation.
- Adding machines to a scheduled reservation that has not started.
- Choosing between hypervisors, and capacity.
- The health poll of a machine, which lacks the hypervisor's credential today (#2349).

## Open risks

1. **Success that is not.** HERD reports what drivers answer. If the uplink does not carry the
   number, both rows say joined and nothing passes.
2. **The card's name must not come back.** An owed removal names a port. If a hypervisor gives a
   new machine an old machine's number, a name made from that number names another card. The
   recipe makes the name from `HERD_request_id`, as it does the machine's.
3. **Half-made machines.** #2586: a hypervisor may not show an unfinished machine by its name. An
   added machine that is dismissed while it is made meets this more often.
4. **Changing a card on a running machine** may need support inside it. Not tried.
5. **Time.** Every add, destroy, and save of every reservation waits its turn in execution
   (#1345). Slice 2 makes long creates happen during a working session and not only at its start.
6. **Reservations that are live at the upgrade.** Their machines have no ports and get none. Their
   owners see D8's sentence until they book again.
7. **Many short-lived cables.** Path finding loads the whole connected part of the graph, and a
   busy hypervisor adds a cable for each card. Slice 1's load test measures it.
8. **The mock proves HERD's half only.**

## Consequences

Easier: a machine is a lab device like any other, and what the wiring learns for switches, such as
VLAN blocks, serves it too.

Harder: an administrator who wants this describes the hypervisor twice, once as a place to make
machines and once as a switch. Cabling holds rows that live for hours. Reservations holds a second
set of states, beside its own.

Rules that change, each in the pull request that builds it, and perhaps others: DYN-REQ-3,
DYN-UI-10, DYN-CREATE-1, DYN-CREATE-21, DYN-CREATE-24, DYN-CREATE-25, DYN-CREATE-26, DYN-DESTROY-2,
DYN-DESTROY-6, INV-DYN-1, RES-CONFLICT-4, TOPO-CONN-11, TOPO-CONN-15, TOPO-FABRIC-1,
TOPO-PCHOICE-1, TOPO-UI-5, TOPO-UIFORK-2, TOPO-INST-6, WIRE-L2-1, WIRE-L2-3, WIRE-GATE-1, and the
"Topology separation" section of `docs/ARCHITECTURE.md`.

## Alternatives considered as a whole

- **Leave networking to the recipe.** Each recipe would join its machines as its author likes. It
  needs nothing of HERD, and HERD could neither show nor undo it.
- **HERD drives the hypervisor's own network layer** (its software-defined zones and networks). It
  is different for each product, and HERD would own a part of the site's network, which ADR 0019
  decided against.
