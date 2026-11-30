"""Input contract for 陶板试烧抗折强度估计."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-ceramic-kiln-bartlett'
TITLE = '陶板试烧抗折强度估计'
METHOD = '贝叶斯岭回归'
TEAM = '葵峪陶板试制工段的试样实验室'
WORKFLOW = '同批粉料在不同保温时间和压坯密度下会产生试烧质量差，所有试样等到破坏性抗折检测才发布会压住后续排程，少见工况又必须保留取样。'
DOWNSTREAM = '向试烧排程交接估计抗折强度及模型预测区间，筛出需保留的破坏性试样。'
RESOURCE = 'firing-coupon-reads'
SAMPLE_FILE = 'panel-kiln-coupon-P3.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'predicted_bending_mpa'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    soak_min: float = Field(ge=0, le=220)
    green_density: float = Field(ge=1.2, le=3)
    moisture_pct: float = Field(ge=0, le=15)
    bending_mpa: float = Field(ge=0, le=120)
    observed: int = Field(ge=0, le=1)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    minimum_mpa: float = Field(39, ge=20, le=70)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
