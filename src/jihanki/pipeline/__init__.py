import logging
from pathlib import Path

import yaml
from rq.timeouts import JobTimeoutException

from .build import Build
from .input import Input
from .output import Output
from .output.notification import send_webhook_async
from .schema import PipelinesFileSchema

log = logging.getLogger(__name__)

_WEBHOOK_FUNC = f"{send_webhook_async.__module__}.{send_webhook_async.__qualname__}"


class Pipeline:
    def __init__(self, name, schema, pipeline_config_file):
        self.name = name
        self.build = Build(schema.build, pipeline_config_file.parent)
        self.input = Input(schema.input)
        self.file = pipeline_config_file
        self.output_configs = [Output(o) for o in schema.output]

    def dictify(self):
        d = {}
        d.update(self.build.dictify())
        d.update(self.input.dictify())
        outputs = []
        for i, output in enumerate(self.output_configs):
            outputs.append(output.dictify())
        if len(outputs) == 1:
            d["Output"] = outputs[0]
        elif outputs:
            d["Outputs"] = {f"Output {i + 1}": o for i, o in enumerate(outputs)}
        return d

    def validate(self, request):
        return self.input.validate(request)

    def deliver(self, job_id: str, success: bool, output_dir, started_at=None):
        log.info(f"Delivering to {len(self.output_configs)} outputs")
        notifications = []
        for output in self.output_configs:
            file_checksums, metadata = output.deliver_artifacts(
                job_id, success, output_dir
            )
            if output.notification_handler:
                notifications.append(
                    (output.notification_handler, file_checksums, metadata)
                )

        for handler, file_checksums, metadata in notifications:
            try:
                handler.notify(job_id, success, file_checksums, metadata, started_at)
            except JobTimeoutException:
                raise
            except Exception as error:
                log.exception(
                    "Could not report job %s result (%s)",
                    job_id,
                    type(error).__name__,
                    exc_info=False,
                )

    def notify_start(self, job_id: str, started_at):
        seen = set()
        for output in self.output_configs:
            handler = output.notification_handler
            if handler:
                handler.notify_started(job_id, started_at, seen)

    def notify_failure(self, job_id: str, reason: str, started_at):
        for output in self.output_configs:
            if output.notification_handler:
                try:
                    output.notification_handler.notify_failure(
                        job_id, reason, started_at
                    )
                except Exception:
                    log.exception("Could not report failure for job %s", job_id)

    def get_env_variables(self, variables):
        return self.input.get_env_variables(variables)


# Both build and notification jobs import this package in a fresh RQ worker.
def _mask_job_fields(record):
    # RQ includes the original positional arguments in structured failure logs.
    if getattr(record, "func", None) == _WEBHOOK_FUNC:
        record.arguments = ()
        record.kwargs = {}
        return True

    args = getattr(record, "arguments", None)
    if isinstance(args, tuple) and len(args) == 2 and isinstance(args[1], Pipeline):
        variables, pipeline = args
        if pipeline.input.secret_fields():
            record.arguments = (pipeline.input.masked_fields(variables), pipeline)
    return True


logging.getLogger("rq.worker").addFilter(_mask_job_fields)


def get_pipelines(file: Path):
    with file.open("r") as f:
        raw = yaml.safe_load(f)

    manifest = PipelinesFileSchema.model_validate(raw)

    pipelines = {}
    for key, pipeline_schema in manifest.pipelines.items():
        pipelines[key] = Pipeline(key, pipeline_schema, file)

    return pipelines
