from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class BuildMaterialOptionsSchema(BaseModel):
    location: str


class BuildMaterialSchema(BaseModel):
    source: Literal["filesystem", "none"] = "none"
    options: BuildMaterialOptionsSchema | None = None


class BuildSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    command: str
    container: str
    user: str = ""
    privileged_command: str = ""
    force_pull: bool = True
    workdir: str = "/var/runner"
    regcred_directory: str = ""
    build_material: BuildMaterialSchema = Field(
        default_factory=BuildMaterialSchema, alias="build-material"
    )
    shared_cache: list[str] = []
    persist_build_logs_to: str | None = None
    timeout_seconds: int | None = Field(default=None, gt=0)


class EnvVarSchema(BaseModel):
    secret: bool = False
    source: Literal["field", "static"]
    fieldname: str = ""
    value: str = ""


class FileFromVarSchema(BaseModel):
    secret: bool = False
    fieldname: str
    destination: str


class InputSchema(BaseModel):
    environment: dict[str, EnvVarSchema] = {}
    files: list[FileFromVarSchema] = []


class DestinationSchema(BaseModel):
    provider: Literal["redis", "filesystem", "s3"]
    options: dict = {}


class NotifySchema(BaseModel):
    destination: Literal["discord", "webhook", "cli", "none"]
    options: dict = {}


class OutputSchema(BaseModel):
    patterns: list[str]
    packager: Literal["zip", "copy"] = "zip"
    destination: DestinationSchema
    notify: NotifySchema


class PipelineSchema(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    build: BuildSchema
    input: InputSchema = InputSchema()
    output: list[OutputSchema]


class PipelinesFileSchema(BaseModel):
    version: str
    pipelines: dict[str, PipelineSchema]
