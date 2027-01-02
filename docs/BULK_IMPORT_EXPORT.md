# Bulk import and export

HERD can round-trip devices, templates, and topologies as CSV or JSON files.
This is the repeatable path for onboarding a fleet into a fresh instance and for
migrating between two instances. Import is a batched caller of the existing
creation logic, not a back door around it: every row is validated against the
same Pydantic schemas and runs through the same create/update service functions
and RBAC as the interactive endpoints.

## Why references travel by name, not UUID

Services reference each other by UUID, and those UUIDs do not match across two
HERD instances. So export emits a resource's foreign references by natural
identity (a name), and import resolves each name back to the target instance's
UUID. The one id a file carries is a topology's own, because topology names are not
unique. The identity keys are:

| Resource | Identity key | Foreign references resolved by |
|---|---|---|
| device | `name` | template by `template_name`; resolved against this instance's templates |
| template | `name` | driver by `driver_name` and, for a dynamic template, hypervisor by `hypervisor_name`; resolved against this instance's drivers and hypervisors |
| topology | `id` (`topology_id` in a CSV), else `name` | each canvas device node by device `name`; resolved against this instance's inventory over HTTP |

For a device or a template the key is the name exactly as the file writes it, spaces at
its ends and upper and lower case included, so a row never updates another device or
template than the one whose name it carries, and HERD's own export, imported back
unchanged, gives each its own values. See [Names with a space at the start or
end](#names-with-a-space-at-the-start-or-end). A topology row updates only the topology it
came from, or none: see [Which topology a row updates](#which-topology-a-row-updates).

Import order matters: import templates before devices (so a device's
`template_name` resolves), and import devices before topologies (so a topology's
canvas device names resolve). A dry run of a device file knows only the templates that are
stored. To see how devices fare on templates you have not imported yet, use
[Rehearsing templates and devices together](#rehearsing-templates-and-devices-together).

## Endpoints

Devices and templates are owned by the inventory service; topologies by the
cabling service. There is no cross-schema bulk path.

| Method and path | Resource | RBAC |
|---|---|---|
| `GET /api/inventory/devices/export?format=csv\|json` | devices | admin |
| `POST /api/inventory/devices/import?format=csv\|json&dry_run=true\|false&create_only=true\|false&template_id=<id>&template_updated_at=<time>` | devices | admin |
| `GET /api/inventory/templates/export?format=csv\|json` | templates | admin |
| `POST /api/inventory/templates/import?format=csv\|json&dry_run=true\|false&create_only=true\|false` | templates | admin |
| `POST /api/inventory/import/rehearsal` | templates and devices together, never written | admin |
| `GET /api/cabling/topologies/export?format=csv\|json` | topologies | any authenticated user |
| `POST /api/cabling/topologies/import?format=csv\|json&dry_run=true\|false` | topologies | any authenticated user (create); creator or admin, per row (update) |

Admin means the admin or superadmin role throughout. Import endpoints accept a
single multipart file field named `file`. `format` defaults to `json`. `dry_run`
defaults to `false`, and so does `create_only`, which the device and template imports
read: see [Creating only](#creating-only).

The web UI offers the same on three pages: **Inventory** and **Templates** (admin only)
and **Topology** (every signed-in user), each with **Export JSON**, **Export CSV**, and
**Import**. The import dialog takes the format from the file's extension (`.csv` is CSV,
anything else JSON), which the **Format** list can change; **Dry run** shows the
preview and **Import now** writes. The dialog lists the rejected rows with their reason
and counts rows from 1, where `row` in the report counts from 0.

The file may be at most 10 MiB (`IMPORT_UPLOAD_BYTES`, issue #1417). A larger
file answers 413 with one item, `{"type": "body_too_large", "loc": ["body"],
"msg": "Request body is larger than <limit> bytes"}`, and nothing is parsed or
written; the import dialog shows its message. `<limit>` is 10485760 when the file
itself is over the bound, or the route's whole-request limit (the
`MAX_REQUEST_BODY_BYTES` setting plus 10 MiB) when the request is larger than
that, however it is sent, chunked or not. Split a larger export into several
files. The file's decode and parse, and an export's rendering, run off the
service's event loop, so other requests keep being answered while a large file
is read.

The device export leaves out dynamic-instance devices, the devices that
execution creates for a booking's dynamic request (they carry a `request_id`).
Such a device lives only as long as the reservation that created it, and its
dynamic template cannot hold a device on import, so another instance would
reject its row with `Template is not a device template` (issue #1068). Every
other device is exported, except one stored too deep (below). The dynamic
templates themselves are still exported and imported (see `hypervisor_name`
above).

The device export also leaves out a device whose stored `field_data` is nested
more than 63 levels deep, which only a row written before the depth bound existed
can be (issue #1857). The import refuses such a value, so the row could not be
imported back, and a record with part of its `field_data` left out would replace
the stored value on import. The service logs one warning per such device, with
`action` `device_left_out_of_export` and the device id, and the response header
`X-Export-Skipped` says how many devices were left out this way (`0` when none
was), for JSON and CSV, as the topology export's header does. An export taken as a
backup does not contain such a device: find it by the id the warning names and
delete it or replace its `field_data`. Every other device is exported as stored, the
values of its `password` fields included, so keep an export file as you would keep the
credentials in it. The web UI does not show the header: a download from the page can
leave a device or a topology out without saying so there.

Topology import enforces the same creator-or-admin gate as
`PUT /api/cabling/topologies/{id}`, per row on the update path: a row that names
a topology created by another user, by its id or by a name only other users'
topologies have, is rejected with a `not_authorized` reason unless the caller is
an admin. So when a user who is not an admin imports the whole export back, their
own topologies are updated and everyone else's rows are rejected. Creating a new
topology by import stays open to any authenticated user, matching
`POST /api/cabling/topologies`.

## Dry run and the per-row report

Every import returns a `BulkImportReport`:

```json
{
  "dry_run": false,
  "total": 3,
  "created": 1,
  "updated": 1,
  "skipped": 0,
  "rejected": 1,
  "rows": [
    { "row": 0, "action": "create", "identity": "switch-01", "reason": null },
    { "row": 1, "action": "update", "identity": "switch-02", "reason": null },
    { "row": 2, "action": "reject", "identity": "switch-03", "reason": "template not found by name: 'Nope'" }
  ]
}
```

- `create`: a new resource would be (dry-run) or was (commit) created.
- `update`: a resource matched by identity would be or was updated. A device row that
  names another template than the device's is a `reject`, never an `update` (see
  [Devices](#devices)), and so is a template row that carries another type than the
  template's (see [Templates](#templates)).
- `skip`: reserved for byte-identical matches; not currently emitted by any
  importer, which all report `update` on an identity match, except a
  [create-only](#creating-only) import, which reports `reject` (the topology importer
  treats a re-import that changes nothing as a no-op update rather than a `skip`).
- `reject`: no change was saved for this row. The `reason` explains why. A device row
  that would have created a device has created none: a device is saved together with its
  place in the `No Pool` group, or not at all. (One case cannot be told: the database
  connection is lost at the very moment the row is being committed. The row then reads
  `the database was unavailable or busy; run the import again`, and the device may be there,
  in its group. Running the file again settles it. If the device was not saved, the row
  creates it. If it was, the row reads `update`, or, in a
  [create-only](#creating-only) import, `reject` with `Device with name '<name>'
  already exists`: that device is then the one the first run saved, unless somebody else
  made one of that name in the meantime.)
  A known defect (issue #2606): a row that updates a device, or creates or updates a
  template, can read `reject` although its change was saved, when the saved row cannot be
  read back. Running the file again then reports `update` for it, or, for a template in a
  [create-only](#creating-only) import, `reject` with `Template with name '<name>' already
  exists`.
  The import continues after a rejection. Each row commits on its
  own except in a topology CSV, where records with exactly the same name commit
  together. If one is rejected, none of that name's changes are saved. Other
  names can still be imported. If a service needed to judge a topology stops
  answering, the request returns 503 with no report. The group in progress
  rolls back. Earlier commits stand, so run the import again. A dry run writes
  nothing. In a JSON import, an item that is not an object is
  rejected with `row is not an object`, and one whose `name` is not a string with
  `name: must be a string`. A topology row whose `id` is present and not a UUID is
  rejected with `id: must be a topology id as an export writes it; without one, the row is
  matched by its name`. A topology item's `canvas` is held to the shape every
  canvas cabling stores must have (TOPO-SHAPE-1 to TOPO-SHAPE-3 in
  `docs/specs/topology.md`): an object whose `nodes` and `edges` are lists of objects;
  on a node, `id`, `data.label`, `data.topologyType`, the device's `id`, `name`,
  `template_name`, `role`, `status`, `topology_type`, `template_icon`, and
  `connection_type`, and the network element's `id`, `label`, and `element_type`
  strings, and `data`, `data.device`, and `data.element` objects; on an edge, `id`,
  `source`, `target`, `data.layer`, `data.source_port_name`, `data.target_port_name`,
  `data.sourcePort`, and `data.targetPort` strings and `data` an object, with an edge
  `id` of at most 255 characters and no NUL character; nested no deeper than 64
  levels, with no `NaN` or infinite number, and no string or key holding a lone
  surrogate. A canvas without that shape is rejected
  with its path, for example `canvas.nodes.2: must be an object`,
  `canvas.edges.0.source: must be a string`, or
  `canvas.nodes.0: is nested deeper than 64 levels`, even when the value is empty,
  zero, or false; a null or absent part passes, except a null node or edge.

With `dry_run=true`, nothing is written and the same report shape is returned.
For all three importers, a dry run is a full rehearsal (issue #1017 for devices
and templates, issue #1064 for topologies): every row goes through the same
create and update path a committing import runs (for devices and templates:
template kind and hardware identity, `field_data` validation, the template type
versus driver connection type rule, unique names; for topologies: name
resolution, validation, the ownership gate, the reservation edit lock, and the
version write), inside a database transaction that is rolled back when the
import ends. A later
row sees an earlier row's write, so a device or template name repeated in one file
reports `create` and then `update`, exactly as the committing import does (`create` and
then `reject` in a [create-only](#creating-only) import). (Two
topologies of one name in one file are told apart by their ids, or rejected.) On the same starting
data, the dry-run report equals the committing report row for row. Run a dry run
first to preview a migration; a committing import can still differ only when the
data changes between the two runs.

Dry runs take turns. Those of devices, of templates, and of
[both together](#rehearsing-templates-and-devices-together) run one after the other, and so
do those of topologies among themselves, so two people who preview the same names get the
report each would get alone; the second waits for the first. A dry run that has waited 60
seconds for its turn answers HTTP 409 with `Other dry runs are still running, so this one was
not started and nothing was stored. Send it again in a minute.`, which the import dialog
shows. A dry run ends when the client that sent it closes its connection. An import that
writes does not wait for a turn. It waits only where a dry run that is running holds a name
or a row it needs, and until that dry run ends.

So a dry run also waits for one with which it has no name in common, and a large one keeps
all the others of its kind waiting. On the stack where this was measured, a dry run of 2,000
devices took about 10 seconds, one of 8,000 about 40, and one of 20,000 about 90; at other
times such dry runs took about two to three times as long. While one of more than about 12,500
devices runs (fewer when it runs slower), every other dry run of devices or templates can
wait its 60 seconds and be refused, and so can a draft in Create with AI, which has its list
checked by such a dry run:

- If yours is refused, nothing is wrong with your file. Send it again when the large one has
  ended.
- If yours is the large one, split the file and dry-run its parts one after the other. Each
  part is judged without the others, so a name that is in two parts reads `create` in both
  reports. A file of about 97,000 devices (about 10 MiB, close to the most an import takes)
  was still running after 15 minutes. The import dialog gives up after 5 minutes and shows
  `No usable answer came back. Nothing was imported: a dry run only checks the file.`; the
  dry run then ends too. Closing the dialog, or choosing another file, does not end a dry
  run: your next one waits for it.

Any signed-in user can dry-run an import of topologies, so any of them can keep the others
waiting in the same way. That dry run also waits for other services while it has its turn,
so it takes longer when one of them does not answer.

## File schemas

Device and template import files must be UTF-8 (a leading byte order mark is
accepted). A file in any other encoding, such as a CSV saved by a spreadsheet tool
in Latin-1, is refused as a whole with HTTP 422 `Import file must be UTF-8
encoded; re-save it as UTF-8 and retry`.

A JSON import file, for devices, templates, or topologies, that the parser cannot
read for its shape is refused as a whole with HTTP 422 `Invalid JSON: the document
is nested too deeply or holds a number too long to read`: one nested deeper than
Python's JSON parser recurses (just under 10,000 levels on the service image's
Python 3.12), or one holding an integer longer than 4,300 digits. Any other JSON
syntax error is refused as a whole too, with HTTP 422 `Invalid JSON: ` and the
parser's message, line, and column. A device or
template `field_data` or `sections` written as JSON text like that, a CSV cell or a
JSON string in a JSON import, rejects only its row, with the reason `a JSON cell is
nested too deeply or holds a number too long to read`.

A CSV import file, for devices, templates, or topologies, may end its lines with
`\n`, `\r\n`, or a bare `\r` (the classic Mac format some spreadsheet tools still
write). Quote a cell to keep a comma or a line break in it, and write a quotation mark
inside a quoted cell twice: `"19"" rack, left"`. A cell may be as long as the file,
so a template whose `icon` is a large data URL exports to CSV and imports back.

A CSV that is not well formed is refused as a whole, by a dry run as by an import, and
nothing is stored. The answer is HTTP 422 `Invalid CSV: the row that begins on line 14 could
not be read: <reason>. Nothing was imported; fix the file and retry`. The header is line 1,
and empty lines and line breaks inside quoted cells count as lines. The reasons:

| Reason | What to look for |
|---|---|
| `a quotation mark is opened and not closed` | a cell of that row that begins with `"` and has no `"` at its end |
| `text follows a closing quotation mark on line 20, so a mark is missing or in the wrong place` | a cell that was opened on line 14 or later and not closed, or a mark inside a quoted cell that is not written twice |
| `a space or a tab stands before the quotation mark that opens a cell` | `a, "b"` where `a,"b"` is meant |
| `a carriage return inside it breaks it in two` | a bare `\r` pasted into a cell that is not quoted |
| `it has text in more cells than the header line has` | a comma in a cell that is not quoted, or text past the last cell of the header line |

One fault is named at a time, so dry-run the file again after you correct it. A row may have
fewer cells than the header: the missing ones are empty. Empty cells past the last heading are
ignored, and a quotation mark inside a cell that does not begin with one, such as `19" rack`,
is part of the cell. Some faults look like a file that is meant so and are not found: a line
break in an unquoted cell, which makes two short rows; a missing comma; a comma too many in a
row whose last cells are empty; a file that was cut off; and an open mark that a later mark
happens to close right before a comma or a line end. Read the counts of a dry run before you
import a file written by hand. For topologies, know that a line that names only one device is
left out of its topology, and the report does not say so.

### Names with a space at the start or end

HERD keeps the name of a device or a template as it was sent, so `led` and `led ` (with a
space at the end) are two devices. A row of a device or template import finds a stored
name only when it is the same character for character:

| Stored | Row | Result |
|---|---|---|
| `led` and `led ` | `led ` | updates `led ` |
| `led` | `led ` | rejected; nothing is written |
| `led ` | `led` | creates `led` |
| neither | `led ` | creates `led `, with its space |

The rejected row's reason names both: `no device is named 'led ', but one is named 'led',
and the names differ only by a space at the start or end; correct the name to update
'led', or give a new device another name`. A tab, a line break, or a no-break space counts
as a space here. A device or template that an earlier row of the same file created counts
as stored, so a file that holds `led` and then `led ` creates the first and rejects the
second on an instance that has neither. In a [create-only](#creating-only) import the
first two rows of the table are both rejected: the first with `Device with name 'led '
already exists` (`Template with name ...` in a template import), the second with the
sentence above, which then ends `give a new device another name`. A new name with a stray space is kept, and the
report does not point it out: before you import a file written by hand, read the
`identity` of the rows a dry run would create (the web dialog only counts them).

A name that refers to something else (a device row's `template_name`, a template row's
`driver_name` and `hypervisor_name`) is looked up as the row writes it, upper and lower
case and spaces included, and only when nothing has that name, with the spaces at its ends
removed. So take care when you move `Twin` and `Twin ` to an instance that has neither:
the template import creates `Twin` and rejects `Twin `, and a device row that names
`Twin ` is then created on `Twin`, with no word of it in the report. Correct the rejected
template's name, and the device rows that name it, before you import the devices.

### Creating only

With `create_only=true` a device import creates devices and never changes one, and a
template import does the same with templates. A row whose `name` a stored device has,
character for character, is a `reject` with the reason `Device with name 'switch-01'
already exists` (in a template import `Template with name 'Arista 7050' already exists`,
when a stored template has it), whatever else the row holds, and what is stored keeps
every value; the other rows are imported as usual. A device or template that an earlier
row of the same file created counts as stored. `updated` is 0 in every report. Use it in
a script that means "add these" and must not overwrite what somebody created in the
meantime. It works for CSV and JSON, and with `dry_run=true`, which reports the same rows
and writes nothing:

```bash
curl -sS -X POST "https://<your HERD host>/api/inventory/devices/import?format=json&dry_run=true&create_only=true" \
  -H "Authorization: Bearer $TOKEN" -F "file=@devices.json"
```

Send the parameter in the address, spelled exactly `create_only`. Another spelling, or a
form field of that name beside `file`, is ignored like anything else the route does not
know, and the import then updates as usual. The report does not say whether the
mode was on.

A value that is not a boolean answers 422 and imports nothing. The import dialog of the
web UI does not offer the mode, and the topology import does not read the parameter.

If the answer to a create-only template import is lost, read the stored templates: each
one names the account that created it (`created_by`) and the time (`created_at`). One that
names another account, or a time before your request, is not from your import. One that
names your account and a later time is from your import or from another request of that
account. The time is the one of HERD's database, so allow for a difference to your own
clock. Neither says what the template holds now: `modified_by` is null until somebody
changes it. A template stored before HERD recorded the creator has a null `created_by`,
which does not mean that it is yours. The export file does not hold the two,
`GET /api/inventory/templates` does. Sending the same file again is safe, and rejects every
name that is stored by then.

A device row finds its template by name, whatever became of that template's own row. When
a create-only template import rejects a template because the name is stored, a device
file imported after it creates its devices on the stored template, which can have other
fields than the one in your file. Read the report of the template import first, and leave
out the devices whose template it rejected.

### Only on the template you read

A script that reads a template, builds device rows for it, and imports them later can say
which template it read. Send `template_id` and `template_updated_at` in the address, the `id`
and the `updated_at` exactly as `GET /api/inventory/templates/{id}` answered them, the
time not rounded (a time with a `+` in its zone has to be encoded; HERD answers a `Z`):

```bash
curl -sS -X POST "https://<your HERD host>/api/inventory/devices/import?template_id=$TEMPLATE_ID&template_updated_at=$TEMPLATE_UPDATED_AT" \
  -H "Authorization: Bearer $TOKEN" -F "file=@devices.json"
```

A row is then written only on that template, and only while nobody has changed it since. Any
other row is a `reject`: the template was changed or renamed, it was deleted, or the row's
`template_name` is another template's. The check is part of writing each row, so a change that
comes while the import runs refuses the rows after it, and the rows before it stay. A change of
the template waits for the row in hand, and for all of a dry run that names the template. Read
the template again, look at what changed, and import the rejected rows with the new values.

The two are optional, belong to the whole file, and come together: one without the other answers
422 and imports nothing. Sent as form fields beside the file they are not read. Without them an
import finds the template by its name alone, as it always did. The import dialog of the web UI does
not send them, and the other imports do not read them.

### Rehearsing templates and devices together

`POST /api/inventory/import/rehearsal` tells you, before anything is written, what a
create-only import of some templates and then one of the devices on them would report. It
takes one JSON document in the form field `file`. The items of its two lists are the ones a
JSON import of templates and one of devices take, and both lists must be there, empty or
not:

```json
{
  "templates": [
    { "name": "Arista 7050", "driver_name": "EOS SSH", "vendor": "Arista", "model": "7050",
      "sections": [{ "name": "Management", "fields": [
        { "key": "ip", "label": "IP address", "type": "string", "required": true } ] }] }
  ],
  "devices": [
    { "name": "switch-01", "template_name": "Arista 7050", "topology_type": "PHYSICAL",
      "field_data": { "ip": "192.0.2.10" } },
    { "name": "switch-02", "template_name": "Arista 7050", "topology_type": "PHYSICAL" }
  ]
}
```

```bash
curl -sS -X POST "https://<your HERD host>/api/inventory/import/rehearsal" \
  -H "Authorization: Bearer $TOKEN" -F "file=@plan.json"
```

The answer is `{"templates": <report>, "devices": <report>}`, two reports of the
[shape above](#dry-run-and-the-per-row-report). Here the template and `switch-01` read
`create`, and `switch-02` reads `reject` with `Required field missing: ip`.

A device whose template was rejected in the same document is rejected too, with `its
template 'Arista 7050' was refused in the same file`. That holds also when a stored
template has the name, where the device import itself would create the device on the stored
one (see [Creating only](#creating-only)). Every other row reads as it would in the two
imports, as long as nothing changes in between, with one consequence of that rule: when a
later device row has the name of a device that was rejected with its template, it can read
`create`, while the device import would create the first of the two and reject the later
one. So when a template was rejected, correct the document and rehearse it again before you
import anything.

The route never writes, and no parameter makes it: send the two lists to the two imports,
the templates first, with `create_only=true`. It takes no CSV. While it runs, a request that
wants one of its new names waits for it to end. A rename of a stored template that the
document's devices use to one of its new template names can be refused with 409 `Another
request held what this one needed; nothing was stored. Send it again`, or can make the
device rows on that template read `reject` with `the database was unavailable or busy; run
the import again`: send the one that was refused again. It takes turns with every other dry
run of devices or templates, as the section on
[dry runs](#dry-run-and-the-per-row-report) says.

### Devices

JSON export is an object with a `resource`, a `version`, and an `items` list;
import accepts that object or a bare list of item objects.

```json
{
  "resource": "devices",
  "version": 1,
  "items": [
    {
      "name": "switch-01",
      "template_name": "Arista 7050",
      "topology_type": "PHYSICAL",
      "status": "AVAILABLE",
      "field_data": { "rack": "A1", "serial": "JPE123" },
      "poll_interval_seconds": null
    }
  ]
}
```

CSV uses the column order `name, template_name, topology_type, status,
field_data, poll_interval_seconds`. `field_data` is a JSON object encoded into a
single cell. `topology_type` is `PHYSICAL` or `CLOUD`; `status` is one of
`AVAILABLE`, `RESERVED`, `OFFLINE`, `MAINTENANCE`, and a new device whose row has no
`status` is `AVAILABLE`. `poll_interval_seconds` is a whole number, 30 or more; one
with a fraction rejects the row.

A row whose `name` matches an existing device updates it in place (unless the import is
[create-only](#creating-only)), and only the
columns the row carries with a value are written: an omitted or empty
`topology_type`, `status`, `field_data`, or `poll_interval_seconds` keeps the
stored value, so a file with only `name, template_name, status` changes the
status and nothing else. A `field_data` cell that is present replaces the whole
object. An import cannot clear a poll interval override; use the device update
route for that. Nor can it move a device to another template: every row must carry a
`template_name` that resolves, and a row that names another template than the device's
is rejected, in a dry run too, with none of its values written: `the device is on
template 'Arista 7050' and the row names 'Arista 7280'; an import cannot move a device
to another template`. A row reports `update` only when the device then holds every
value the row carries in the columns above, except that a `field_data` key sent null or
empty takes its field's default when the template sets one; a CSV column or a JSON key
that is none of the columns is not read. Beside templates `Twin` and `Twin ` (with a
space at the end, which the API stores) a row names each of them as the export writes it.
A row for a new device must carry
`topology_type`, or it is rejected with `missing required field: topology_type`.

### Templates

```json
{
  "resource": "templates",
  "version": 1,
  "items": [
    {
      "name": "Arista 7050",
      "template_type": "device",
      "driver_name": "arista-eos",
      "hypervisor_name": null,
      "exclusive": true,
      "icon": null,
      "description": "Top-of-rack switch",
      "vendor": "Arista",
      "model": "7050",
      "part_number": "DCS-7050",
      "sections": [
        {
          "name": "General",
          "fields": [
            { "key": "rack", "label": "Rack", "type": "string", "required": false }
          ]
        }
      ],
      "poll_interval_seconds": null
    }
  ]
}
```

CSV column order: `name, template_type, driver_name, hypervisor_name, exclusive,
icon, description, vendor, model, part_number, sections, poll_interval_seconds`.
`sections` is the JSON section/field definition list encoded into a single cell.
`template_type` is `device`, `port`, or `dynamic`, and `device` when empty.
`driver_name` is empty for a port template; a device template must resolve a
driver and supply `vendor` and `model`. A new template needs at least one section.

A row whose `name` matches an existing template updates it (unless the import is
[create-only](#creating-only)), and only the columns the
row carries with a value are written, as for devices: an empty column keeps the stored
value, so an import cannot clear one. An empty `sections` list, `[]`, counts as empty: it
keeps the stored sections. A `driver_name` or `hypervisor_name` of nothing but white
space counts as empty too, for a new template and an existing one, unless a driver or
hypervisor has exactly that name. Nor can an import change a template's type: a row that carries
another `template_type` than the template's is rejected, in a dry run too, with none of
its values written: `the template is of type 'device' and the row says 'port'; an import
cannot change a template's type`. A `template_type` that is none of the three, `Device`
or `device` with a space after it among them, is rejected too, for a new template and an
existing one: `template_type: Input should be 'device', 'port' or 'dynamic'`. A row
reports `update` only when the template then holds every value the row carries in the
columns above, as the import reads it: `exclusive` and `poll_interval_seconds` as below, a
CSV text cell without the quote an export puts before a formula character, and `sections`
as the template API reads them. A CSV column or a JSON key that is
none of the columns, or no part of a section or a field, is not read. A row whose template
someone deletes during the import is rejected with `Template not found`.

A cell that cannot be read rejects its row, for a new template and an existing one.
`exclusive` is `true`, `yes`, `y`, or `1`, or else `false`, `no`, `n`, or `0`, in upper or
lower case, with or without white space around it. When empty, it is true for a new
template and keeps an existing one's value. Anything else is rejected with
`exclusive: must be true, yes, y, or 1, or else false, no, n, or 0`.
`poll_interval_seconds` is a whole number, 30 or more; one with a fraction rejects the row.
As text it may have a sign, white space around it, and single underscores between its
digits: `+90` and `9_0` are both 90.

`hypervisor_name` (issue #1024) is set only on a `dynamic` template and names the
hypervisor its instances are created on; it is empty or null for every other
template. On import it resolves against this instance's registered hypervisors by
name, as `driver_name` resolves drivers, so a dynamic template round-trips when the
target instance has a hypervisor and a Hypervisor-type recipe driver of the same
names. An unknown name rejects the row with `hypervisor not found by name:
'<name>'`; a dynamic row with no `hypervisor_name` is rejected on create (`Dynamic
templates must have a hypervisor`), and a `hypervisor_name` on a non-dynamic row is
rejected (`hypervisor_id is only valid on dynamic templates`). On an update row the
column moves the template to the named hypervisor; leaving it empty keeps the stored
one. A file exported before this column existed still imports: the missing column
reads as empty. The hypervisor's endpoint and credential are not exported; register
the hypervisor on the target instance first.

### Topologies

JSON is the lossless round-trip format. Each item is a topology's `id` and `name` plus
its `canvas` (the React Flow nodes and edges). On export, each node's
`data.device.id` is replaced by the device `name` under `data.device.name`: the name the
device has now in inventory, also when it was renamed after the topology was saved. A
device that was deleted, or that the person exporting may not see, is written under the
name saved with the topology. When inventory does not answer, the export fails with a 503
and there is no file; try again. On
import, that name resolves back to a local device id. A topology whose stored canvas
does not have the shape above is left out of the export, JSON or CSV, and the
response header `X-Export-Skipped` says how many were left out (`0` when none was).

#### Which topology a row updates

Two topologies may have the same name, with one owner or with two, so the export writes
each topology's id and the import goes by it. A row updates only the topology it came
from, or none:

| The row | Stored here | Result |
|---|---|---|
| has an id | the topology with that id, which you may update, under the row's name | updates it |
| has an id | that topology, under another name | rejected: correct the name, or remove the id |
| has an id | that topology, created by another user (you are not an admin) | rejected, `not_authorized` |
| has an id | no topology with that id, and none with the name | creates it |
| has an id | no topology with that id, but one you may update with the name | rejected: remove the id to update that one, or give the new one another name |
| has an id | no topology with that id, and only other users' with the name (you are not an admin) | rejected, `not_authorized`: give the new one another name |
| has no id | one topology you may update with exactly the name | updates it |
| has no id | more than one you may update with the name; for a CSV, more than one at all | rejected: add the id |
| has no id | only other users' with the name | rejected, `not_authorized` |
| has no id | none with the name | creates it |
| would create a topology | none with the name, but one with the name less the spaces at its ends | rejected: correct the name |

Within one file, two rows with one id are both rejected, as is a row with no id
whose name another row has. In a CSV, a wrong or missing id can split one topology
into several records. If any record is rejected, the importer keeps no changes for
that exact name, even when the other lines have valid ids. A new topology keeps
the name as written, including spaces and letter case. Each rejection appears in
the dry run with its reason. An unchanged record that needs no write can still
report `update`.

For example, if you and another user each own a topology named `Lab`, the other
user's lines can block your changes. Correct any mistakes in the rejected lines or
remove those that belong to the other topology, then import again. To rename a
topology, use its page.

What this means for the usual files:

- **HERD's own export, imported back here unchanged**, by anyone, while no topology was
  edited, renamed, or deleted since, and no device renamed or deleted, changes no canvas,
  creates no topology, and adds no
  version, whatever the topologies are called and whichever devices were renamed before the
  export. Each row
  reports `update` or, for a topology you may not update, `reject`. (Three kinds of device
  can still change, because they are in the file under the name saved with the topology: one
  that was deleted, one that was renamed and that the person who exported may not see, and
  one whose id in the saved topology is not a device id, which only a canvas written through
  the API can hold. When a device that the person importing may see has that name, the
  topology is joined to it, with a new version, as it should be for a device deleted and
  registered again; when none has, the row is rejected.) With
  an older export, a topology that you may update and that was edited since gets what the
  file holds, with a new version; one renamed since is rejected; and one deleted since is
  created again and is yours, unless another topology has its name now. In a CSV,
  a rejection still prevents changes to any other record with that exact name.
- **A file from another HERD** carries ids this one does not have. Each of its topologies
  is created, those that share a name too, and importing the file a second time rejects
  every row instead of overwriting or duplicating. To update the topologies here from it,
  remove the ids (the `topology_id` column, or every item's `id`): the rows are then
  matched by name.
- **A file with no ids**, written by hand or exported before HERD wrote them, is matched
  by name. A CSV of an older HERD has the edges of two topologies of one name under one
  name; that row is rejected. Export again to get the ids.
- **To make a copy**, give the item a new name and remove its id.

A JSON row needs its `canvas` to update a topology: one that leaves it out, sets it to
null, or writes it under another key (such as `canvas_data`) is rejected with `the row has
no canvas, ...`, in a dry run too, and the topology keeps what it holds. To empty a
topology, write an empty canvas, `{"nodes": [], "edges": []}`. A row with no canvas that
matches no topology creates an empty one.

A re-import that changes nothing on the canvas is a no-op update (no new version is
appended); names and other fields the editor fills in from inventory do not count as a
change. A changed row rewrites the canvas and appends a new version.

Update safety mirrors the interactive `PUT /topologies/{id}` reservation-scoped
lock: a topology whose canvas would change while a `PENDING`, `PENDING_PROVISION`, or
`ACTIVE` reservation of another user is booked on it is not silently rewired. Any change
to the canvas counts, a moved device included. That row is rejected
with the reason `topology is in use by an active reservation owned by another
user; bulk import cannot rewire it`, and the rest of the batch still processes.
Admins bypass this lock, and a user's own reservation never blocks their own
import, exactly as the interactive edit path behaves. When the reservations service
does not answer, the check is skipped and the update goes ahead.

Unlike the interactive `PUT`, an import names no revision (issue #1813, TOPO-EDIT-7):
a row replaces the stored canvas from a file, not from a canvas it read. An
update the import writes moves the topology's `revision`, so an editor open on that
topology is refused when it next saves the canvas it read before the import.

```json
{
  "resource": "topologies",
  "version": 1,
  "items": [
    {
      "id": "0d3f6a0e-6a0c-4b53-9a3e-3c1f5f1f8f43",
      "name": "Spine-Leaf Lab",
      "canvas": {
        "nodes": [
          { "id": "n1", "data": { "device": { "name": "spine-01" }, "label": "spine-01" } },
          { "id": "n2", "data": { "device": { "name": "leaf-01" }, "label": "leaf-01" } }
        ],
        "edges": [
          { "id": "e1", "source": "n1", "target": "n2", "data": { "layer": "L1" } }
        ]
      }
    }
  ]
}
```

CSV is a flat edge list with the column order `topology_name, source_device,
source_port, target_device, target_port, layer, topology_id`. Each line is one canvas
edge, with the endpoint devices named; the lines with one `topology_id` and one
`topology_name` are one topology, and one row of the report. A line you add to an exported
file needs its topology's id too: without it, that line and the other lines of its name
are rejected, and none of them is written. A topology, device, or port name is read
exactly as its cell writes it, so do not put a space after the commas. The port cells carry the ports chosen for that
edge in the editor (`data.source_port_name` and `data.target_port_name`, the keys
the fork save honors); a canvas saved before those keys existed falls back to the
legacy `data.sourcePort` and `data.targetPort`, and an edge with no chosen port
exports empty cells. Import writes a non-empty port cell back to
`source_port_name` or `target_port_name` and leaves an empty cell's side
unconstrained, so exporting and re-importing a topology keeps its port
assignments (issue #1006). CSV is a convenience view of the wiring graph:
it does not carry isolated nodes (a device node with no edges) or where each device
stands on the canvas, so use JSON when a topology has unconnected devices. A CSV whose
lines are the topology's own edges, in any order, changes nothing, so those are kept; a
CSV that adds, removes, or changes a line between two devices replaces the topology's
whole canvas with what the file holds, and they are lost from it (the version before the import still has them).

CSV also does not carry network element nodes or their attachment edges (see
[TOPOLOGY_EDITOR.md](TOPOLOGY_EDITOR.md#network-elements)): the CSV row shape
is keyed by resolved device names on both ends, and an element endpoint has no
device name to resolve to, so a row for it would just be blank and
meaningless. This is a documented limitation of the CSV format, not a bug:
CSV is the intentionally lossy interchange format, and JSON round-trips a
topology's element nodes and attachments byte-for-byte, same as it does for
every other canvas node kind.

## CSV formula-injection neutralization (issue #910)

Every free-text CSV cell HERD writes (topology names, device and port names on
the topology export, device and template names and their free-text columns on
the inventory exports, and the utilization report's owner, device, and group
names) is passed through `herd_common.csv_safety.csv_safe_cell` before
it is written. A cell whose text begins with a spreadsheet formula trigger
(`=`, `+`, `-`, `@`, a tab, or a carriage return), ignoring any leading ASCII
spaces, gets a single quote prefixed. A text that is one or more apostrophes and then
such a text gets one more too (`'=1+1` is written `''=1+1`): written as it is, it would
be the same cell as the name `=1+1`, and an import would read the two as one (issue
#2377). The quote is the OWASP-recommended
neutralization: every common spreadsheet application treats a leading `'` as
a marker that the cell is literal text and never evaluates what follows, and
the quote itself is not shown to the user. This exists because topology
names, and the device and port names carried in a topology's canvas, are
free text any authenticated user controls (they are not validated against
inventory), so an unneutralized cell would let one user plant a formula that
runs when another user, including an admin, opens the export in a
spreadsheet.

A column that is already a fixed enumeration (`topology_type`, `status`,
`template_type`, a purpose category) or a formatted number or boolean is
never passed through the helper, so it is never quoted. A column that carries
a JSON blob (`field_data`, `sections`) is JSON-encoded first and is never
inspected for a trigger character either: its first character is always `{`
or `[`.

The topology, device, and template CSV **importers** are the exact inverse: a
leading single quote is stripped from a text cell, via
`herd_common.csv_safety.csv_unsafe_cell`, but only when what follows it is a
text the export quotes, i.e. only when the quote is
one `csv_safe_cell` could have added on export. A value that legitimately
begins with an apostrophe for its own reason (a name like `'quoted`) carries
no trigger after that quote and is left completely alone, so it is never
mangled by an import. This is what makes the round trip exact: exporting a
topology, device, or template named `=1+1` and importing that CSV straight
back in restores the literal name `=1+1`, not `'=1+1`. A CSV exported before issue
#2377 was fixed holds the cell `'=1+1` for both names and is read as `=1+1`, and its
cell `''=1+1`, for the name `''=1+1`, is read as `'=1+1`; export again, or use JSON,
when a name starts with one or more apostrophes and a trigger. The utilization
report has no CSV importer at all, so it needs only the export-side
neutralization.

The frontend's client-built "by template" CSV export (Reporting page) carries
its own copy of the same neutralization, `csvSafeCell` in
`frontend/src/lib/csvSafety.ts` (imported by `ReportingPage.tsx`), applied to
the template name before
`escapeCsvCell`'s RFC 4180 comma/quote/newline quoting, so the neutralizing
quote rides inside that quoting rather than in front of it.

## Validation on import

A topology import runs the existing `build_adjacency_graph` and validate path
before any write, exactly as the interactive topology editor does. An edge whose
two devices have no physical path through the cabling graph is rejected with a
`topology validation failed` reason that names the two devices, and the topology
is not created. A canvas node whose device name does not exist in the target
instance's inventory is rejected with an `unresolved device names` reason. Both reasons
put a name with a space at either end in quotes.

## Device visibility on topology import

Topology import is open to any authenticated user, so a non-admin caller must
not learn anything about a device outside their device-group visibility that
`POST /topologies/{id}/validate` would not already tell them (issue #763's
visibility oracle). The import route resolves the caller's visibility once per
request the same way validate does: admins are unfiltered and never trigger
the lookup, and an unanswerable inventory lookup fails closed with a 503 and
writes nothing. A canvas device name that resolves to a real device outside
the caller's visible set is folded into that row's `unresolved device names`
reason, so a hidden device and a nonexistent one produce an identical
rejection. A device reference that carries a raw id with no name at all
(bypassing name resolution) is redacted from the canvas before validation
runs, so it can only ever surface as the existing `missing_device` reason and
never reaches the L3 pass. A non-dry-run row that references a hidden device
is rejected and stores nothing. CSV import parses into the same canvas shape
before this gate runs, so it is covered identically.

## Out of scope

Reservations, ACL grants, users, and notification preferences are not part of
bulk import/export (inventory and topology only). This is point-in-time file
import/export, not a live sync between instances. Driver packages keep their own
upload path (see [DRIVERS.md](DRIVERS.md)).
