# Accepted Risks

Known weaknesses we chose not to fix, and why. Report anything not listed here as described in
[SECURITY.md](../SECURITY.md).

## Open

### WAF Common Rule Set Blocks Some Request Reasons

- **What.** With `waf_enabled = true`, `AWSManagedRulesCommonRuleSet` blocks requests whose body
  matches its patterns. A reason containing markup such as `<script>` matches
  `CrossSiteScripting_BODY`. Slack shows the user a generic error; the CLI gets `403`. Other
  Slack payloads may match too.
- **Why accepted.** The rule set is the standard baseline for public endpoints. A real reason
  rarely contains markup, and per-field exceptions inside a managed rule group add rules to
  maintain for little gain.
- **Mitigation.** The user rephrases the reason. The WAF log names the rule that blocked the
  request. If a rule blocks real traffic, set it to Count in a web ACL you manage and attach that
  with `waf_web_acl_arn` instead.

### WAF Inspects Only the First 16 KB of a Body

- **What.** API Gateway passes WAF the first 16 KB of a request body, and the module counts
  `SizeRestrictions_BODY` instead of blocking it. Content after 16 KB is not inspected.
- **Why accepted.** Slack modal submissions can exceed the rule's 8 KB limit, so blocking on size
  would break Slack. A larger inspection limit costs extra per request.
- **Mitigation.** Every Slack request must carry a valid Slack signature, which the Lambda
  verifies. The Lambda rejects CLI bodies over 64 KiB and CLI payloads over 16 KiB.

### The Slack Header Check Tests Presence, Not Validity

- **What.** The API Gateway request validator rejects a Slack-route POST only when
  `X-Slack-Signature` or `X-Slack-Request-Timestamp` is missing. A request with made-up values
  still reaches the Lambda and can cold-start it.
- **Why accepted.** API Gateway cannot check an HMAC. The validator removes the cheapest case,
  an empty POST, without needing WAF.
- **Mitigation.** The Lambda verifies the signature and timestamp and rejects the request.
  API Gateway throttling and the optional WAF rate limit bound the volume.

### A CLI Proof Can Be Replayed for About 90 Seconds

- **What.** The Lambda accepts a CLI identity proof up to 60 seconds after it was signed, and up
  to 30 seconds ahead for clock skew. Within that window, someone holding the exact request body
  can send it again. The replay repeats the identical request: account, permission set, duration
  and reason cannot change. It can post a duplicate approval message and audit entry, and an
  auto-approved request can be granted again with a later expiry. The nonce in the proof is
  random but not stored, so it does not stop a replay. STS itself accepts a presigned
  GetCallerIdentity for about 15 minutes regardless of `X-Amz-Expires`, so a leaked body is a
  bearer token at any third-party GetCallerIdentity verifier that does not require its own
  signed audience header.
- **Why accepted.** Stopping replays needs a nonce store, a stateful resource, against an attack
  that needs the exact body from inside a TLS session and only repeats the caller's own request.
- **Mitigation.** The short window. The body travels only over TLS, and the Lambda never logs the
  proof. Sending the replay through API Gateway also needs a valid request signature from an
  organization principal.

### Async Retries Are Off Only for Function Errors

- **What.** A deferred Slack run (Approve, Discard, a form submission) takes its stored item by
  deleting it before it starts. A run that fails after that is lost, and the user has to click or
  submit again. Its reference message reaches the dead-letter topic only if the run times out or
  crashes outside its listener; Bolt catches errors raised inside a listener. The `live` alias has
  `maximum_retry_attempts = 0`, because a retry would only find its item gone.
- **Why accepted.** Keeping the item until the run finishes would let a redelivered event run
  the same click twice, repeating its Slack posts or grant. Asking the user to click again is
  the safer failure.
- **Mitigation.** With `aws_sns_topic_subscription_email` set, the dead-letter message names the
  listener and the Slack user ([dead-letter messages](architecture.md#dead-letter-messages)).
  Lambda's own redeliveries, after throttling or a Lambda system error, find the item gone and
  do nothing.

### The 5.0.0 Upgrade Has Downtime

- **What.** The apply that upgrades to 5.0.0 destroys the old API Gateway APIs and creates a new
  one with new URLs. Slack and the CLI fail until the Slack Request URL and CLI configuration are
  updated.
- **Why accepted.** Running both APIs side by side for a release would keep the HTTP API, which
  supports neither WAF nor resource policies, alive longer.
- **Mitigation.** [UPGRADE-5.0.md](../UPGRADE-5.0.md) does everything that does not need the new API
  before the apply, and lists the steps to run right after it.

### Published 4.x Versions Keep the Forgeable Code

- **What.** Each published Lambda version keeps its own code and stays invocable by version
  number. Versions from 4.x with the CLI route on still trust the identity in the event, so
  anyone allowed `lambda:InvokeFunction` on them can forge a CLI request for another user. Every
  4.x version also holds the Slack secrets in its environment variables.
- **Why accepted.** Terraform does not delete previously published versions, so the module cannot
  remove them during the upgrade.
- **Mitigation.** [UPGRADE-5.0.md](../UPGRADE-5.0.md) makes deleting the requester's 4.x versions
  and rotating both Slack secrets required steps after the apply. The revoker's nightly pruning
  keeps the newest version below `live`, the last 4.x one, so it does not remove them all.

### An S3 Outage Loses Audit Records from the Bucket

- **What.** Audit writes fail open. When S3 fails or is slow, grants and revocations go ahead
  without their S3 audit record, so Athena queries miss them. A reconciliation sweep stops
  trying S3 after its first failed or slow (over 1 s) write.
- **Why accepted.** Blocking grants or expiry on S3 would turn an S3 incident into an access
  incident: grants stop, or access outlives its expiry.
- **Mitigation.** Each lost entry is written in full to the Lambda's CloudWatch logs, which are
  then the record. A grant whose audit write failed shows a warning in the requester's grant
  message and, when S3 accepts it, an `incomplete` entry.

### An Extension Requested Near Expiry Can End Access Early

- **What.** A new grant of access the user already holds replaces the earlier revoke only once
  IAM Identity Center confirms it. If the earlier revoke fires while the new grant is still being
  created, it removes the access. The new request still shows Granted until its own end time.
- **Why accepted.** The failure is toward less access, never more.
- **Mitigation.** The earlier request shows Ended in Slack. The user requests again.

### A Click and Request Expiry Can Cross

- **What.** Expiry takes no [click lock](architecture.md#click-lock). If the revoker shows a
  request as Expired in the moment between a click's read of the request and its Processing
  update, the click still grants. The other way round, a revoker that read the request while it
  was Pending can show Expired over Approved, so live access looks expired.
- **Why accepted.** The window is under a second. The click's read of the request already stops
  a click that Lambda held for minutes. Making expiry take the lock would give the revoker access
  to the requester's table.
- **Mitigation.** The grant has its normal revoke schedule and audit record, so access still ends
  on time and the audit log shows it.

## Closed

### Direct Lambda Invoke Could Forge a CLI Identity (Fixed in 5.0.0)

Before 5.0.0 the Lambda took the CLI caller's identity from the API Gateway event, so anyone
allowed `lambda:InvokeFunction` on it could invoke it directly with an event naming another
user. The CLI now sends a presigned `sts:GetCallerIdentity` proof, and the Lambda takes the
identity from STS's answer.

### Access Could Outlive Its Expiry When Scheduling Failed (Fixed After 5.0.1)

Up to 5.0.1 the requester granted first and scheduled the revocation last, so a failed schedule
or a Lambda timeout during the grant left access live until the next reconciliation sweep. The
revocation is now scheduled before the grant, and nothing is granted if scheduling fails.
