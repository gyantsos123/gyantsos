# Confirm Salesforce Shield is recording events

The script, this guide, and an example report are in [gyantsos123/gyantsos](https://github.com/gyantsos123/gyantsos/tree/main/shield-event-generator).

[Open the example output](https://gyantsos123.github.io/gyantsos/shield-event-generator/example-output.html). That page is a real run, so you can see the report before you run anything.

This guide is for a customer admin who wants to prove that Event Monitoring is receiving activity. The script does not insert fake events. Salesforce creates the events when the script does real work in the org. You then compare what the script printed with what Event Monitoring stored.

There are two places those events show up, and they are not the same thing.

- **Event Log Objects** are the real-time records you can query with SOQL: `ApiEvent`, `ReportEvent`, `ListViewEvent`, and the others below. They usually appear within a few minutes. This is what the script checks before it exits.
- **Event Log Files** are the hourly CSV files on the `EventLogFile` object. They are not available the moment the script finishes. Wait until the hourly file for that hour has been generated, typically within about an hour.

A third path, Real-Time Event Monitoring streaming, publishes the same real-time events to a subscriber. This script does not subscribe to the stream. It confirms the **stored** event objects. Streaming only helps if you already have a subscriber watching. Storage has to be on for the SOQL checks below to return rows.

## What you need before you run

- A sandbox, or another non-production org, with Salesforce Shield or the Event Monitoring add-on.
- In **Setup → Event Manager**, storage enabled for every event type you want to prove. Querying an event whose storage is off returns “entity type does not support query.” The activity still happened. There is just no stored row to read. At minimum, turn on storage for **Api Event**, **Report Event**, and **List View Event**. Also turn on **Bulk API Result Event**, **File Event**, and **Permission Set Event** if you want those in the real-time objects.
- The Salesforce CLI (`sf`), logged in as a user who can:
  - call the REST API
  - query Account, Contact, Lead, Opportunity, Case, Task, and Report
  - run one report and open one list view
  - create and delete one Account, one small file, and one empty permission set, and assign that permission set to themselves
  - read the stored events (**View Real-Time Event Monitoring Data**)
- Python 3.9 or newer. No extra packages.

## Run it

1. Log in. This login itself is a real event. It is separate from the generator.

   ```bash
   sf org login web --alias "Customer Org"
   ```

2. Open `em_event_generator.py` and set the alias to the one you just created.

   ```python
   TARGET_ORG = "Customer Org"
   ```

   The connected-app id in the line under that is a label from a demo org. You do not have to change it. The events your org stores will carry your own `ConnectedAppId`.

3. From the folder that contains the script:

   ```bash
   python3 em_event_generator.py
   ```

   The run takes several minutes. It waits and re-queries the event objects so rows that arrive a little late are included.

4. Copy the run id from the first lines of output. It looks like `EMGEN20261010T195609Z`. Every query the script sends includes that id, and `ApiEvent.AdditionalInfo` stores it as `{"emgen":"EMGEN..."}`. That is how you separate this test from everyone else’s activity.

## What the script does in the org

It queries Account, Contact, Lead, Opportunity, Case, Task, and User. It also runs a count, a `queryAll`, and a `queryMore` when an object has more than 200 rows. It runs one existing report, opens one list view, and runs a Bulk API 2.0 query of 30 Accounts. It uploads a tiny text file and downloads it. It creates an empty permission set, assigns it to the user you logged in as, then removes the assignment.

It then deletes the test account, the file, and the permission set. Those records go to the Recycle Bin. The names start with the run id, for example `EMGEN20261010T195609Z Event Generator`. Empty the Recycle Bin when you are done if you do not want them left there.

It does not log out, and it does not open Lightning or Classic. A Tooling API read is included on purpose. That call should **not** create an `ApiEvent`.

## How to read the script output

The script prints three things, then writes a JSON file.

**While it runs**, each action is `[ok]` or `[FAILED]`. A failed report or list view means that event will not be stored, usually because the user cannot run a report or the org has no list view. The login line is expected to say `[FAILED] login: not attempted`. The generator reuses the CLI session. It does not log in a second time.

**When it finishes**, `Events this generator caused` is the list to trust. Each block has the time Salesforce stored (`EventDate`, in UTC and Eastern), the event object, the username, and a short description. You want `ApiEvent` rows whose query or additional info contains the run id, plus one `ReportEvent` and one `ListViewEvent`.

`Other events stored in the same window` is activity in the same minutes that the script could not tag. `Verification queries against the event objects` is the script reading the event objects. Those reads are real API calls, so they create more `ApiEvent` rows. Their query text names `ApiEvent`, `ReportEvent`, and the other event objects. They are not the test activity.

**Coverage** is the pass/fail summary:

| Line | Confident result |
|---|---|
| `received` ApiEvent Query, QueryAll, QueryMore, DeleteSoft | Stored |
| `received` ReportEvent and ListViewEvent | Stored |
| `not queryable in this org` | Storage is off for that type in Event Manager. Turn it on and run again if you need that type. |
| `not produced by the action` for LoginEvent and LogoutEvent | Expected. See below. |
| `received` Tooling API produced no ApiEvent | Expected. The Tooling call was invisible to `ApiEvent`. |

The same report is written next to the script:

- `emgen-latest.json` and `emgen-latest.html` — the most recent run
- `emgen-<run id>.json` and `emgen-<run id>.html` — that run, kept

Open the JSON and use:

- `runId`, `windowStart`, `windowEnd` — the test window
- `actions` — what the script attempted, and whether each call succeeded
- `coverage` — the same pass/fail list as the terminal
- `generatorEvents` — one object per stored event, including `eventDate`, `type`, `summary`, and `fields`
- `queryErrors` — event objects that could not be queried

The script also writes `emgen-<run id>.html` next to the JSON. Open that file in a browser. It lists what the script did, the events Event Monitoring stored, and the coverage result. `emgen-latest.html` is the same report for the most recent run. [The example output](https://gyantsos123.github.io/gyantsos/shield-event-generator/example-output.html) shows what that file looks like.

To read the same run again without sending more activity:

```bash
python3 em_event_generator.py --verify-only
```

## Event Log Objects to expect

These are queryable within minutes when storage is enabled. Times below are `EventDate`.

| Object | What you should find | If it is missing |
|---|---|---|
| `ApiEvent` | Many rows. `Operation` is `Query`, `QueryAll`, `QueryMore`, or `DeleteSoft`. `ApiType` is `REST` or `Bulk API`. `Query` or `AdditionalInfo` contains the run id. Deletes are the test account, the file (`ContentDocument`), the permission-set assignment, and the permission set. | Storage for Api Event is off, or the CLI session is an External Client App JWT. That kind of session does not emit `ApiEvent`. Use `sf org login web`. |
| `ReportEvent` | One row for the report the script ran. `Operation` is a report run. `Name` is the report name. | The report call failed. Check the `[ok] report-run` line. |
| `ListViewEvent` | One row. `Name` is the list view. `QueriedEntities` is the object, usually Account. | The list-view call failed, or List View storage is off. |
| `BulkApiResultEvent` | The bulk result download, only after you enable storage. | In orgs where storage is off, the query fails and the script says the object is not queryable. The bulk **query** is still on `ApiEvent` with `ApiType` = `Bulk API`. |
| `FileEvent` | The file download, only after you enable storage. | Same as above. The upload and download still appear as `RestApi` in the hourly file, and the lookup appears on `ApiEvent`. |
| `PermissionSetEvent` | The assign and the unassign, only after you enable storage. | The create, assign, and delete still appear as REST calls on `ApiEvent` only for the deletes (`DeleteSoft`). Creating the permission set is a REST write, which `ApiEvent` does not record as a query. |

Do not expect these from the generator:

| Object | Why it will not be there |
|---|---|
| `LoginEvent` | The generator does not log in. The earlier `sf org login web` does create one `LoginEvent`. Look for that login’s time, not the run id. |
| `LogoutEvent` | Logout is recorded when someone clicks **Log Out** in the Salesforce UI. |
| `LightningUriEvent` | Lightning Experience page views only. |
| `UriEvent` | Salesforce Classic page views only. |
| `LoginAsEvent` | An admin used Login As. This script does not. |
| Threat Detection events (`ApiAnomalyEvent`, `ReportAnomalyEvent`, `CredentialStuffingEvent`, `SessionHijackingEvent`) | Salesforce computes these. A short test does not produce them. |

## SOQL to check the Event Log Objects

`ApiEvent`, `ReportEvent`, and `ListViewEvent` are big objects. The filter can use `EventDate` only (and `EventIdentifier` for a single row). `ORDER BY` is `EventDate DESC` only. A `WHERE` on `Query`, `Username`, or `AdditionalInfo` fails. Query the time window, then find the run id in the results.

Use the `windowStart` value from the JSON. The example below is the shape, not your time.

```sql
SELECT EventDate, Username, Operation, ApiType, QueriedEntities,
       RowsProcessed, Query, AdditionalInfo, ConnectedAppId, OperationStatus
FROM ApiEvent
WHERE EventDate >= 2026-10-10T19:56:00.000Z
ORDER BY EventDate DESC
LIMIT 200
```

A test row looks like this:

- `Query` contains `EMGEN20261010T195609Z`, or
- `AdditionalInfo` is `{"emgen":"EMGEN20261010T195609Z"}`

Rows whose `Query` is `SELECT ... FROM ApiEvent` or `FROM ReportEvent` are the script checking its work. Set them aside.

```sql
SELECT EventDate, Username, Name, Format, RowsProcessed, Operation
FROM ReportEvent
WHERE EventDate >= 2026-10-10T19:56:00.000Z
ORDER BY EventDate DESC
LIMIT 50
```

```sql
SELECT EventDate, Username, Name, QueriedEntities, RowsProcessed
FROM ListViewEvent
WHERE EventDate >= 2026-10-10T19:56:00.000Z
ORDER BY EventDate DESC
LIMIT 50
```

Run the same pattern for `BulkApiResultEvent`, `FileEvent`, and `PermissionSetEvent` only after storage is on. If the object is off, Salesforce returns an error that the entity does not support query. That is a setup gap, not a failed test.

The login from `sf org login web`, if you want to see it:

```sql
SELECT EventDate, Username, LoginType, Status, Application
FROM LoginEvent
WHERE EventDate = TODAY
ORDER BY EventDate DESC
LIMIT 20
```

`TODAY` is allowed on these objects. A filter on `Username` is not.

## Event Log Files to expect

Wait until the hourly file exists. `LogDate` is the day the activity happened. `Interval` = `Hourly` and `Sequence` is the hour.

```sql
SELECT Id, EventType, LogDate, Interval, Sequence, LogFileLength
FROM EventLogFile
WHERE LogDate = TODAY
AND Interval = 'Hourly'
AND EventType IN ('RestApi', 'Report', 'BulkApi2', 'ContentTransfer')
ORDER BY Sequence DESC
```

Download `LogFile` for the hour you ran the script. In the CSV, search for the run id and for the URIs below.

| EventType | What from this test belongs in that file | What you will not find there |
|---|---|---|
| `RestApi` | Each REST call: `/query`, `/queryAll`, `/composite`, `/analytics/reports/`, `/sobjects/.../listviews/`, `/jobs/query`, `/sobjects/Account`, `/sobjects/ContentVersion`, `/sobjects/PermissionSet`. The query text contains the run id. | The Tooling call is also a REST call, so it **is** in this CSV, under `/tooling/query`. It still does not create an `ApiEvent`. |
| `Report` | The synchronous report run. | Not `ReportExport`. The script runs the report. It does not export it. |
| `BulkApi2` | The Bulk API 2.0 query job: created, in progress, and complete. | Not `BulkApi`. That type is Bulk API 1.0. This script uses Bulk API 2.0. |
| `ContentTransfer` | The file upload and the download of `VersionData`, when your org writes that file type for this action. | If the hourly `ContentTransfer` file has no row, use `FileEvent` after storage is enabled. Do not expect `DocumentAttachmentDownloads` for this test. |

`ApiTotalUsage` is a daily total. This test increases that total. It does not list the individual queries. `Login` gets a row from `sf org login web`, not from the generator. `Logout`, `URI`, and `LightningPageView` are not produced by this script.

There is no Event Log File whose job is “permission set assigned.” That detail is `PermissionSetEvent` in the real-time objects, after storage is on. The REST calls that created and deleted the permission set are in `RestApi`.

## A result you can trust

You are done when all of these are true.

1. The terminal shows a run id, and `emgen-<run id>.json` and `emgen-<run id>.html` are next to the script.
2. `coverage` says `received` for `ApiEvent` Query, QueryAll, and DeleteSoft. QueryMore is `received` when some object had more than 200 rows. If every object is smaller, QueryMore says it was not produced. That is an org-size limit, not a monitoring failure.
3. `coverage` says `received` for `ReportEvent` and `ListViewEvent`.
4. A SOQL query on `ApiEvent` for `windowStart` returns rows whose `Query` or `AdditionalInfo` contains the run id.
5. After the hourly file is generated, the `RestApi` CSV for that hour contains the same run id.

`BulkApiResultEvent`, `FileEvent`, and `PermissionSetEvent` are extra proof. They count only after you enable storage and run the script again. Until then, an error that the entity does not support query is the expected reading, and the underlying REST and Bulk activity is already on `ApiEvent` and, an hour later, on `RestApi` and `BulkApi2`.
