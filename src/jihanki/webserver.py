import hmac
import json as json_mod
import logging
import os
import re
from pathlib import Path

import yaml
from rq import Queue
from rq.utils import get_call_string
from sanic import Sanic
from sanic.response import json, text

from .pipeline import get_pipelines
from .redis import redis_connection
from .worker import run_job

log = logging.getLogger(__name__)

TIMEOUT_MINUTES = os.environ.get("TIMEOUT_MINUTES", "5")

# Set up pipeline
pipeline_location = os.environ.get("PIPELINES_LOCATION", "pipelines.yaml")
log.info(f"Starting Jihanki with pipeline location {pipeline_location}")
pipelines = get_pipelines(Path(pipeline_location))

for name, pipeline in pipelines.items():
    log.info(
        f"Pipeline '{name}' docker view:\n{yaml.dump({name: pipeline.dictify()}, default_flow_style=False, sort_keys=False)}"
    )

app = Sanic("Jihanki")

q = Queue(connection=redis_connection, deault_timeout=10 * 60)

token = os.environ["JIHANKI_TOKEN"]


@app.on_request
async def token_checker(request):
    if request.path.startswith("/healthz"):
        log.debug("Allowing healthcheck request")
        return

    if "Authorization" not in request.headers:
        return json({"error": "No token"}, status=401)

    auth_parts = request.headers["Authorization"].split(" ")
    if auth_parts[0] != "Token":
        return json(
            {"error": "Invalid authorization type. Only Token is allowed"}, status=403
        )

    if auth_parts[1] != token:
        return json({"error": "Invalid token"}, status=403)


@app.get("/")
async def hello_world(request):
    return text("Beep boop")


@app.get("/healthz")
async def healthcheck(request):
    return text("OK")


@app.post("/api/v1/job")
async def enqueue_job(request):
    log.info("Working on enqueueing job")
    if request.json is None:
        log.info("No json body")
        return json({"error": "Missing JSON body"}, status=400)

    if "pipeline" not in request.json:
        log.info("No pipeline")
        return json({"error": "Missing pipeline"}, status=400)

    keys = request.headers.getall("Idempotency-Key", [])
    if not keys:
        return _enqueue_new(request)
    if len(keys) != 1 or not re.fullmatch(r"[!-~]{1,255}", keys[0]):
        return json({"error": "Invalid Idempotency-Key"}, status=400)

    receipt = f"jihanki:idempotency:{keys[0]}"
    body = json_mod.dumps(request.json, sort_keys=True).encode()
    digest = hmac.digest(token.encode(), body, "sha256").hex()

    def submit_once(pipe):
        previous = pipe.get(receipt)
        if previous is not None:
            saved_digest, job_id = json_mod.loads(previous)
            if not hmac.compare_digest(saved_digest, digest):
                return json({"error": "Idempotency-Key already in use"}, status=409)
            return json({"job_id": job_id})

        pipe.multi()
        response = _enqueue_new(request, pipe)
        if response.status == 200:
            record = json_mod.dumps([digest, response.raw_body["job_id"]])
            pipe.set(receipt, record, ex=24 * 60 * 60)
        return response

    return redis_connection.transaction(submit_once, receipt, value_from_callable=True)


def _enqueue_new(request, pipe=None):
    requested_pipeline = request.json["pipeline"]

    if requested_pipeline not in pipelines:
        log.info(f"Unknown pipeline: {requested_pipeline}")
        return json({"error": "Pipeline not found"}, status=400)

    pipeline = pipelines[requested_pipeline]
    validation_result = pipeline.validate(request)
    if validation_result is not None:
        log.info(f"Validation failed: {validation_result}")
        return json({"error": f"Validation failed: {validation_result}"}, status=400)

    # RQ otherwise builds the description from the raw request arguments.
    description = None
    if pipeline.input.secret_fields():
        description = get_call_string(
            "jihanki.worker.run_job",
            (pipeline.input.masked_fields(request.json), pipeline),
            {},
            max_length=75,
        )

    job = q.enqueue(
        run_job,
        request.json,
        pipeline,
        description=description,
        # Failed jobs keep their arguments, which can include secrets.
        failure_ttl=0,
        # A pipeline can override the global TIMEOUT_MINUTES default
        job_timeout=pipeline.build.timeout_seconds or int(TIMEOUT_MINUTES) * 60,
        pipeline=pipe,
    )
    return json({"job_id": job.id})
