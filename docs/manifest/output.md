# output

A list of output configurations. Each entry defines which artifacts to collect, how to package them, where to deliver them, and how to notify on completion.

Jihanki reports success only after all outputs finish delivery. Each output
sends its own result, even when outputs share a webhook. If a later delivery
fails, files already delivered stay in place.

```yaml
build:
  # [...]
input:
  # [...]
output:
  - patterns:
      - out/**
      - build/*.bin
    packager: zip
    destination:
      provider: filesystem
      options:
        location: /out
    notify:
      destination: webhook
      options:
        url_from_env: BUILD_SUCCESS_WEBHOOK
```

### Fields

Output files in jihanki **MUST** be placed in `/out`.
If the configured `patterns` match no files, Jihanki treats the job as failed
and skips artifact delivery and success notification.

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `patterns` | list of strings | Yes | | Glob patterns matched against the workdir to select artifacts |
| `packager` | string | No | `zip` | Packaging method: `zip` or `copy` |
| `destination` | map | Yes | | Where to deliver the packaged artifacts |
| `notify` | map | Yes | | How to notify on completion |

## packager

The packager is what collects the files found earlier using patterns from the container and prepares them for delivery. 

| Value | Description |
|-------|-------------|
| `zip` | Creates a ZIP archive containing all matched files |
| `copy` | Copies matched files into a directory named after the job ID (filenames only, paths are not preserved) |

## destination

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `provider` | string | Yes | Destination type: `filesystem`, `redis` or `s3` |
| `options` | map | Yes | Provider-specific options |

### `filesystem` provider

Copies packaged artifacts to a directory on disk.

| Option | Type | Required | Description |
|--------|------|----------|-------------|
| `location` | string | Yes | Target directory path |

### `redis` provider

Stores a single packaged file in Redis as binary data.

| Option | Type | Required | Default | Description |
|--------|------|----------|---------|-------------|
| `key_prefix` | string | No | `""` | Prefix prepended to the job ID to form the Redis key |
| `expiry_seconds` | int | No | `86400` | TTL for the Redis key in seconds |

### `s3` provider

Uploads packaged files to S3 using `PutObject`. The `copy` packager writes
`<job-id>/<filename>` and `zip` writes `<job-id>.zip`.

```yaml
destination:
  provider: s3
  options:
    bucket: builds
    endpoint: https://storage.example.com/uploads
    retry_seconds: 60
```

Only `bucket` is required. Boto3 resolves the region and credentials on the
worker. Grant it `s3:PutObject` on the destination. Set `region` to override
the default. Custom endpoints use path-style addressing and support URL prefixes.

By default, Boto3 handles retries. A positive `retry_seconds` replaces that
policy with a per-file window starting at the first attempt. The worker retries
only the failed file every five seconds after connection errors, timeouts or
HTTP 408, 429, 500, 502, 503 or 504. The window limits new attempts. The job
timeout covers all uploads. If delivery fails, completed uploads remain in S3.

## notify

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `destination` | string | Yes | Notification type: `discord`, `webhook`, `cli`, or `none` |
| `options` | map | When not `none` | Destination-specific options |

### `discord` destination

Posts a message to a Discord webhook once. Jihanki does not retry Discord posts.

| Option | Type | Required | Description |
|--------|------|----------|-------------|
| `webhook` | string | Yes | Discord webhook URL |

### `webhook` destination

Posts job results as JSON to an HTTP endpoint. Use the final URL. Redirects are
not followed and only 2xx responses count as success.

On connection errors, timeouts, HTTP 429 or 5xx responses, Jihanki schedules
retries of the same notification after 10 seconds, 1 minute and 5 minutes.
Actual delivery depends on worker availability. The build runs only once.
Receivers should handle duplicate deliveries for the same `job_id`.

If Redis fails while queuing a result, the worker sends it directly once.
If the queue acknowledgement was lost, both deliveries can arrive.

The payload contains `job_id`, `success`, `files`, `started_at`, `completed_at`,
and `duration_seconds`. A failed job sends `success: false`, an empty `files`
map, and an `error` summary. `started_at` is captured when the worker starts running the
job, while `completed_at` is captured after Jihanki finishes delivering that
job's artifacts or handling a failure. Receivers should use these fields instead of webhook arrival
time when calculating durations.

| Option | Type | Description |
|--------|------|-------------|
| `url` | string | Webhook URL (provide one of `url` or `url_from_env`) |
| `url_from_env` | string | Environment variable name containing the webhook URL |
| `headers` | map | Optional static HTTP headers to send with the webhook |
| `headers_from_env` | map | Optional map of header name to environment variable for secret header values |
| `notify_start` | boolean | Send a running event before the build. Defaults to `false`. |

#### Build progress

Set `notify_start: true` under `notify.options` to send a start event
to the result URL with the same headers when the worker picks up a build.

```json
{"job_id":"job-123","status":"running","started_at":"2026-04-20T12:00:00Z"}
```

The worker sends one start per distinct URL and set of headers if any
matching output opts in. It tries once and continues if delivery fails.
Direct requests use a 1-second connect timeout and a 2-second read timeout.
Both count against the job timeout.

Use the result's `success` field even if the start never arrives.
Ignore starts received after a result.

### `cli` destination

Prints build results to the log. Takes no options. Useful for testing.

### `none` destination

No notification is sent. The `options` field can be omitted.
