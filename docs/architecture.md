# Architecture

## Components

- **access-requester** Lambda, behind one REST API ([api-gateway.md](api-gateway.md)). It serves Slack and the [CLI](cli.md), decides on requests, grants access and schedules its removal.
- **access-revoker** Lambda. It removes access when a schedule fires, sweeps for assignments nobody scheduled, and handles request expiry and approver reminders.
- **attribute-syncer** Lambda, only with `attribute_sync_enabled = true` ([attribute-sync.md](attribute-sync.md)).
- **EventBridge Scheduler** one-time schedules (group `schedule_group_name`). Each grant gets one that revokes it. Each pending request gets an expiry that removes the Approve/Discard buttons after `request_expiration_hours`. A pending request that mentions approvers also gets a reminder for them ([Approver Mentions](configuration.md#approver-mentions)).
- **EventBridge rules** that start the revoker on `schedule_expression` (revocation sweep, default nightly at 23:00 UTC) and `schedule_expression_for_check_on_inconsistency` (warning only, default every 2 hours).
- **Config bucket** (`config_s3_bucket_name` output): the approval rules (`config/approval-config.json`, written by Terraform) and the requester's cache. Approval rules live here rather than in Lambda environment variables because those are capped at 4 KB in total, which large rule sets exceed.
- **DynamoDB table** named after `requester_lambda_name`: requester state: [deferred Slack runs](#deferred-slack-runs) and the [click lock](#click-lock).
- **Audit bucket** ([audit.md](audit.md)).
- **SSM parameters** holding the Slack bot token and signing secret ([slack.md](slack.md)).

## Request Flow

1. **Intake.** In Slack, the requester opens the `access` or `group-access` shortcut and submits the form. Slack posts it to `POST /access-requester`, and the Lambda checks Slack's signature. With the CLI, `elevator` signs the request with the caller's SSO session and posts it to `POST /access-requester-cli`. The Lambda proves the caller's identity through STS and maps it to an Identity Store user and then a Slack user.
2. **Decision.** The approval rules decide: deny (no matching statement, requester not allowed, or no approvers), grant at once (approval not required, or self-approval), or ask for approval. See [configuration.md](configuration.md) and the [decision diagram](Diagram_of_processing_a_request.png). Every request, from either path, is posted to `slack_channel_id`, so approvers see CLI requests in the same place.
3. **Approval.** An approver clicks Approve or Discard. Until then, if the request mentions approvers, the revoker reminds them in the request's thread with growing intervals (`approver_renotification_*`). After `request_expiration_hours`, it removes the buttons and records the request as `Expired`. Once a request is decided, its thread gets no more replies except failures (see [Slack notifications](#slack-notifications)).
4. **Grant.** The requester first creates a one-time schedule that revokes the access at a fixed end time. Then it creates the user-level account assignment (or adds the user to the group). No failure can leave access live without a revoke. What happens next depends on what IAM Identity Center confirms:
   - **Granted.** It writes a `grant` audit entry and deletes the other revoke schedules for the same access (account + permission set + user, or group + user) that end at or before the new end time. Those requests show Extended. Of two grants racing for the same access, exactly one schedule survives. A shorter re-request leaves the longer schedule in place; the earlier revoke ends the access.
   - **Refused** (the create call is rejected, or the assignment ends `FAILED`). It deletes only its own schedule and shows the request as Failed.
   - **Unknown** (a timeout, a 5xx, a polling error or a `ConflictException`). It keeps every schedule, because the create may have gone through. The request shows Unconfirmed and says that an earlier revoke may end the access sooner.
   - **Still provisioning** when the wait runs out. It keeps every schedule and shows the request as Granted, still provisioning. The wait ends 60 seconds before the Lambda timeout (`lambda_timeout`), or 20 seconds after a CLI request arrives, since API Gateway gives up at 29 seconds. The CLI then reports success with the revoke time.
5. **Revocation.** When the schedule fires, the revoker checks that the assignment (or membership) exists, deletes it, writes a `revoke` audit entry and updates Slack. It never shows "Access ended" while the deletion is still running: a deletion still in progress 60 seconds before the timeout fails the run, so Lambda retries it. If the access is missing while IAM Identity Center is still creating it, the revoker schedules the same revoke again 5 minutes later and ends the run without an audit entry or a Slack update. Each later run checks again, with no limit on the number of checks. If it is missing with nothing in flight, the revoker deletes its schedule and writes a `revoke` entry with `error_message` `assignment not found at revoke time`. It shows Ended only on a request that says the access is live, and otherwise replies "Nothing to revoke" in the request's thread. Ended is sent to the requester by direct message, even when the request message is gone or cannot be updated.
6. **Sweep.** The nightly revoker run deletes every user-level assignment that has no pending revocation schedule, in the accounts and permission sets the rules name. It also removes every member of a configured group (`group_config`) who has no pending revocation schedule. The 2-hourly check only warns in Slack about them.

The sweep is the safety net for everything else. It catches an assignment made by hand and a scheduled revocation that failed every retry (a one-time schedule deletes itself after firing). In each case access ends at the next sweep at the latest.

## Deferred Slack Runs

Slack drops a request that is not answered within 3 seconds. So the requester answers first and does the slow work (Approve, Discard, form submissions, loading the form's options) in a second, asynchronous invocation of itself. Bolt calls these lazy listeners.

That second invocation carries no Slack secret:

1. After checking Slack's signature, the requester stores the request body in its DynamoDB table, named after `requester_lambda_name`. It drops Slack's verification `token`, `response_url` and `response_urls` first, adds an `sso_elevator_deferred` marker, and signs the result with the Slack signing secret. Slack's own signature and timestamp are not stored.
2. It invokes itself with a reference message that names the stored item.
3. The deferred run deletes the item as it reads it, so a redelivered message finds nothing and does nothing. The rebuilt request then passes the same signature check as any Slack request, so an item older than 5 minutes, or one written without the signing secret, is rejected. The deferred run also requires the marker, and the Slack route refuses any request that carries it, so a stored item replayed to the public endpoint does nothing.

Items expire after an hour. Lambda drops an asynchronous event older than 4 minutes, which keeps it inside the signature window.

If the item cannot be stored, or Lambda rejects the invoke with a 4xx, nothing runs. A button click gets an ephemeral "Could not process your click right now, please try again", and its buttons stay live. A shortcut or form gets a direct message, "Could not submit your access request right now, please try again"; the typed input is lost. If the invoke times out or Lambda answers with a 5xx, the item may still run, so it is kept and the user is told "Your click may not have gone through; if nothing happens within a minute, try again."

### Dead-Letter Messages

With `aws_sns_topic_subscription_email` set, a deferred run sends its event to the dead-letter SNS topic only when it times out, crashes outside its listener, cannot delete its item, or is dropped by Lambda. Bolt catches an error raised inside a listener, so a run that fails there, or ends with a non-200 status, sends nothing. For the requester that event is only the reference message:

```json
{
  "source": "sso-elevator/requester-lazy-ref",
  "version": 1,
  "lazy_ref": "lazy#<32 hex characters>",
  "listener": "handle_button_click",
  "slack_user_id": "U0123ABCD",
  "channel_id": "C0123ABCD",
  "message_ts": "1700000000.000100"
}
```

`channel_id` and `message_ts` are present for a button click only. The requester's logs name each run by the last 8 characters of `lazy_ref`. The requester cannot read an item without deleting it, since it has no read access to the table, and the item is gone once its run starts or its hour is up. A run that cannot delete its item, including when DynamoDB's answer is lost, fails, so its reference reaches the topic rather than being dropped as already run. Revoker and attribute-syncer dead-letter messages are unchanged.

At DEBUG, Slack Bolt logs every incoming Slack request in full, including the verification token and response URLs. `log_level` does not reach Bolt's logger, but a DEBUG root logger does, such as Lambda's own application log level set to DEBUG. Use that only briefly, and only where the logs are as protected as the Slack secrets.

## Click Lock

Two clicks on the same request can run at once in different Lambda containers: two Approves, or an Approve and a Discard. A lock item per request message, `request#<channel id>#<message ts>`, lets only one of them decide. Only conditional writes change it, and it expires after 7 days.

- Approve takes the lock after the approval rules permit the approver. Discard takes it before updating the request message.
- The lock is `claimed` while the request message changes to Processing and the requester's Identity Center user is resolved. It turns `granting` just before the revoke is scheduled, and `done` when the grant ends or the request shows Discarded. Marking it `done` is tried twice.
- A click that wins the lock then reads the request message. If its buttons are gone (Processing, Expired, Discarded, Approved or Failed), the lock turns `done` and the click grants nothing. The revoker expires requests without the lock, and Lambda can run a queued click up to 4 minutes late, so the lock alone cannot stop an Approve on an Expired request. If the message cannot be read or is not found, the lock is given back and the clicker is asked to try again.
- A click that finds the lock held, or the request already decided, gets the ephemeral "This request was already decided". A `granting` or `done` lock is never taken over. A `claimed` lock older than `lambda_timeout` plus a minute, and at least 5 minutes old, belongs to a run that died; the next click takes it over. A queued Approve can still reach a Discard's lock after that, if the Discard's `done` write failed, because its user and group lookups run before it claims; the card check after the claim stops it.
- A run that stops before the grant gives the lock back, so a failed Discard leaves the buttons usable. A failed Approve gives it back only after the request shows Failed, so its Failed cannot land on another click's Approved. A run that dies after showing Processing leaves no buttons; the requester submits again.
- If DynamoDB fails, the click gets the ephemeral "Could not process your click right now, please try again" and the request stays Pending.
- Before each approver reminder, the revoker reads the lock with a consistent read, which is its only access to the table. A `granting` or `done` lock stops the reminders, even when a failed card update left the buttons showing. A reminder that reads the lock just before a click lands can still post once. Locks expire after 7 days, so a request still showing buttons after that gets reminders again.

## Slack Notifications

Slack makes everyone @-mentioned in a thread reply follow that thread, so the approvers mentioned in "waiting for your approval" are notified of every later reply. Once a request is decided, Elevator therefore posts nothing new in its thread except failures: "Granting access failed", "Nothing to revoke", and the fallback below. Card edits notify nobody.

- Granted (with any warnings) and ended go to the requester by direct message with a link to the request, whatever their channel membership or `send_dm_if_user_not_in_channel`. If the DM fails, Elevator replies in the thread and mentions the requester instead.
- Replies to a clicker are ephemeral, visible only to them, on account and group requests alike. They cover: already decided, discard failed, not allowed to approve, a request made before an Elevator upgrade, and an approver Slack could not look up. Slack does not deliver them to someone outside the channel; such a failure is only logged.

## Outage Behaviour

The requester calls Organizations, IAM Identity Center and the Identity Store on every request. To keep working through throttling or a short outage of those APIs, it caches three lists in the config bucket (`cache_enabled`, on by default): accounts, permission sets and Identity Store users. The user list cache only serves the CLI's caller lookup. Slack requests, and the grant step on either path, list Identity Store users uncached, so an Identity Store outage still fails them.

- Each lookup calls the API and reads the cache in parallel. The API answer wins whenever there is one; the cache is rewritten when the answer differs.
- If the API fails, the cached copy is used and a warning is logged. If both fail, the request fails.
- The cache never expires: a stale list is better than none during an outage, and every successful call refreshes it.
- An empty API answer never overwrites a non-empty cache; an empty account or user list is more likely an API fault than the truth.
- The lookup waits up to 5 seconds for the cache read, even when the API has already answered, then abandons it. A cache rewrite runs before the request goes on. So a slow S3 can add up to 5 seconds plus the write time to each lookup.
- Cache failures never fail a request; they are logged as warnings (`Failed to get cached ...`, `Failed to cache ...`).

The revoker and attribute-syncer never use the cache: removing access must work from current data, not a snapshot.

Other dependencies, and what an outage of each does:

- **Config bucket, at cold start.** The requester and revoker read the approval rules when they start (or, with SnapStart, after each restore). If the read fails, the Lambda fails to start rather than run with no rules. Warm environments keep working.
- **SSM or Slack, at requester cold start.** The requester reads both Slack secrets and calls Slack's `auth.test` before serving anything, so CLI requests fail too while Slack is unreachable for a cold start. The revoker and attribute-syncer read the bot token per invocation and carry on without Slack if it fails: access is still removed.
- **DynamoDB.** Without the requester's table, Slack clicks and form submissions fail with a message to the user ([deferred Slack runs](#deferred-slack-runs)). The CLI does not use the table.
- **Audit bucket.** Audit writes never block a grant's scheduling or a revocation; lost entries go to the Lambda's CloudWatch logs. See [audit.md](audit.md) and [accepted risks](accepted-risks.md#an-s3-outage-loses-audit-records-from-the-bucket).
- **EventBridge Scheduler.** If the revocation schedule cannot be created, nothing is granted: the requester reports the request as failed in Slack and writes an `incomplete` audit entry. If the older schedules of the same access cannot be deleted after a grant, they stay and the requester's grant message says the extension may end at the earlier time.

When a revoker run fails with a function error, Lambda retries it up to 2 times (its async default). This is deliberate: revocation is idempotent, and a retry minutes later beats waiting for the nightly sweep. The attribute-syncer gets 0 retries after a function error; the next scheduled run picks up the work. Lambda still redelivers an event to either function after throttling or a Lambda system error.
