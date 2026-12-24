"""Single-owner cloud settings and an opaque workspace revision."""
import json
from typing import Annotated, Literal, get_args
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter
from sqlalchemy import text
from sqlalchemy.orm import Session
from .db import get_db

router = APIRouter(prefix="/api/sync", tags=["sync"])

@router.get("/state")
def state(db: Session = Depends(get_db)):
    if db.get_bind().dialect.name != "postgresql":
        return {"mode":"local","workspace":None,"revision":0,"preferences":{},"version":0}
    return dict(db.execute(text("SELECT 'cloud' AS mode, workspace, revision, preferences, version FROM nexus_sync WHERE id=1")).mappings().one())

ProfileId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]{1,36}$")]
Entry = Annotated[str, StringConstraints(max_length=160)]
Order = Annotated[list[Entry], Field(max_length=128)]
Theme = Literal["dark", "midnight", "aurora", "cyberpunk", "matrix", "titanium", "ocean", "minimal", "light", "oled"]
WidgetSizes = Annotated[dict[Annotated[str,StringConstraints(pattern=r"^[a-z]+(~[1-9][0-9]{0,2})?$",max_length=40)],
                             Literal["1x1","2x1","2x2","4x1","full"] | Annotated[str, StringConstraints(pattern=r"^grid:([1-9]|1[0-2]):(11[2-9]|1[2-9][0-9]|[2-9][0-9]{2}|1[01][0-9]{2}|1200)$")]], Field(max_length=128)]


Hex = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
Colors = dict[Literal["ink", "panel", "raised", "line", "text", "mute", "sidebar", "secondary", "success", "warning", "error", "info"], Hex]


class WidgetOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: Annotated[str, StringConstraints(max_length=80)] = ""
    color: Hex = "#64d8e6"
    query: Annotated[str, StringConstraints(max_length=100)] = ""
    order: Literal["source", "title", "reverse"] = "source"
    limit: int = Field(default=5, ge=1, le=50)
    dataSource: Literal["notes", "events", "projects"] = "notes"
    chartStyle: Literal["bars", "line", "table"] = "bars"
    chartDays: Literal[7, 14, 30] = 7
    financeDays: Literal[7, 30, 90, 365] = 30
    financeMetric: Literal["balance_cents", "income_cents", "expense_cents"] = "balance_cents"
    taskFilter: Literal["all", "urgent", "important", "today", "high"] = "all"
    subtitle: Annotated[str, StringConstraints(max_length=100)] = ""
    refreshSeconds: Literal[0, 60, 300, 900] = 0


WidgetSettings = Annotated[dict[Annotated[str, StringConstraints(pattern=r"^[a-z]+(~[1-9][0-9]{0,2})?$",max_length=40)],
                                WidgetOptions], Field(max_length=128)]


class SavedTheme(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    theme: Theme
    accent: Hex
    colors: Colors


class Visual(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    font: Literal["inter", "system", "sans", "serif", "mono"] = "inter"
    headings: Literal["inherit", "sans", "serif", "mono"] = "inherit"
    scale: Literal["small", "normal", "large", "largest"] = "normal"
    radius: Literal["sharp", "small", "medium", "large", "round"] = "medium"
    cards: Literal["solid", "glass", "transparent", "elevated", "minimal"] = "solid"
    background: Literal["solid", "glow", "gradient", "animated"] = "glow"
    sidebar: Literal["narrow", "standard", "reference", "wide", "widest"] = "reference"
    motion: Literal["off", "reduced", "subtle", "normal", "cinematic"] = "normal"


    monoFont: Literal["jetbrains","consolas","system"] = "jetbrains"
    sidebarOpacity: Literal["solid","soft","clear"] = "solid"
    sidebarBlur: Literal["none","soft","strong"] = "none"
    wallpaperBlur: Literal["none","soft","strong"] = "none"
    sidebarContent: Literal["both","labels","icons"] = "both"
    speed: Literal["fast","standard","slow"] = "standard"
    hoverEffect: Literal["on","off"] = "on"
    cardMotion: Literal["on","off"] = "off"
    pageMotion: Literal["on","off"] = "on"
    backgroundMotion: Literal["on","off"] = "on"
    aiMotion: Literal["on","off"] = "on"
    particles: Literal["on","off"] = "on"
    loadingMotion: Literal["on","off"] = "on"

    wallpaper: Annotated[str, StringConstraints(max_length=10000, pattern=r"^data:image/webp;base64,UklGR[A-Za-z0-9+/]+={0,2}$")] | None = None


PageSectionId = Literal["module","history","assistant","goals","habits","health","training","volley",
                        "courses","grades","study","savings","notices","averages","lessons","budgets",
                        "recurring","inbox","nextvolley","recentvolley","volleyskills","runs"]


class PageSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: PageSectionId
    wide: bool
    visible: bool


def distinct_sections(rows: list[PageSection]) -> list[PageSection]:
    if len({row.id for row in rows}) != len(rows):
        raise ValueError("duplicate section")
    return rows


def page_sections(rows: list[PageSection]) -> list[PageSection]:
    if not {"module","history","assistant"} <= {row.id for row in rows}:
        raise ValueError("missing core page section")
    return distinct_sections(rows)


Sections = Annotated[list[PageSection], Field(min_length=3,max_length=len(get_args(PageSectionId))), AfterValidator(page_sections)]
PageLayouts = Annotated[dict[Annotated[str,StringConstraints(pattern=r"^/[a-z-]{1,32}(/[a-z0-9-]{1,32})?$")], Sections], Field(max_length=128)]


CardKey = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,39}$")]


class CardPlacement(PageSection):
    id: CardKey


CardLayouts = Annotated[dict[CardKey, Annotated[list[CardPlacement], Field(max_length=32),
                                               AfterValidator(distinct_sections)]], Field(max_length=32)]


class NavStyle(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    label: Annotated[str,Field(max_length=60)]
    group: Annotated[str,Field(max_length=40)]
    icon: Literal["default","star","book","time","folder","ai","activity"]


Navigation = Annotated[dict[Annotated[str,StringConstraints(pattern=r"^/[a-z-]{0,32}$")], NavStyle], Field(max_length=32)]


QuickAction = Literal["plan-day","plan-week","plan-focus","plan-matrix","plan-goal","plan-habit","new-project",
                      "new-event","new-task","new-note","new-transaction"]


def unique_actions(actions):
    if len(set(actions)) != len(actions):
        raise ValueError("Azioni rapide duplicate")
    return actions


QuickActions = Annotated[list[QuickAction], Field(max_length=11), AfterValidator(unique_actions)]


WidgetId = Annotated[str, StringConstraints(pattern=r"^[a-z]+(~([1-9][0-9]?|1[01][0-9]|12[0-8]))?$", max_length=40)]
WidgetIds = Annotated[list[WidgetId], Field(max_length=128)]


class Grid(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dashboardOrder: WidgetIds
    dashboardHidden: WidgetIds
    dashboardWide: WidgetIds
    dashboardSizes: WidgetSizes
    widgetSettings: WidgetSettings


def valid_grid(grid: Grid) -> Grid:
    ids = set(grid.dashboardOrder)
    if not ids or len(ids) != len(grid.dashboardOrder):
        raise ValueError("invalid widget order")
    for entries in (grid.dashboardHidden, grid.dashboardWide, grid.dashboardSizes, grid.widgetSettings):
        if not ids.issuperset(entries) or len(set(entries)) != len(entries):
            raise ValueError("invalid widget instance")
    return grid


Grids = dict[Literal["desktop", "mobile", "commandMobile"], Annotated[Grid, AfterValidator(valid_grid)]]


class Appearance(BaseModel):
    grids: Grids = Field(default_factory=dict)
    quickActions: QuickActions = Field(default_factory=list)
    navigation: Navigation = Field(default_factory=dict)
    cardLayouts: CardLayouts = Field(default_factory=dict)
    pageLayouts: PageLayouts = Field(default_factory=dict)
    visual: Visual = Field(default_factory=Visual)
    colors: Colors = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid", strict=True)
    theme: Theme
    accent: Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]
    compactSidebar: bool
    favoritePaths: Order
    navOrder: Order
    hiddenTabs: Order
    dashboardOrder: Order
    dashboardHidden: Order
    dashboardWide: Order
    dashboardSizes: WidgetSizes = Field(default_factory=dict)
    widgetSettings: WidgetSettings = Field(default_factory=dict)
    density: Literal["standard", "compact", "comfortable"]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: ProfileId
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    appearance: Appearance


profiles_adapter = TypeAdapter(Annotated[list[Profile], Field(min_length=1, max_length=24)])
class InterfaceProfile(Profile):
    workspaceId: ProfileId


interface_adapter = TypeAdapter(Annotated[list[InterfaceProfile],Field(max_length=12)])
theme_adapter = TypeAdapter(Theme)

class ReminderTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True,min_length=1,max_length=60)]
    category: Annotated[str, StringConstraints(max_length=30)]
    lead_minutes: int = Field(ge=5,le=1440)


class PreferenceChange(BaseModel):
    version: int = Field(ge=0)
    patch: dict

@router.patch("/preferences")
def preferences(body: PreferenceChange, db: Session = Depends(get_db)):
    allowed = set("savedThemes colors profiles activeProfile theme badges quietFrom quietTo accent hiddenTabs hiddenWidgets compactSidebar favoritePaths navOrder recentCommands dashboardOrder dashboardHidden dashboardWide density timeZone clock dateFormat tasksView tasksUrgency".split())
    patch=json.dumps(body.patch,allow_nan=False,ensure_ascii=False,separators=(",",":"))
    allowed.update(("visual", "recentColors", "dashboardSizes", "pageLayouts", "navigation", "interfaceProfiles"))
    allowed.update(("grids","cardLayouts","reminderTemplates","widgetSettings","quickActions"))
    limit = 512000 if {"grids","profiles","interfaceProfiles","cardLayouts","widgetSettings"} & body.patch.keys() else 16000
    if not body.patch or set(body.patch)-allowed or len(patch.encode("utf-8")) > limit:
        raise HTTPException(422,"Preferenze non valide")
    try:
        if "grids" in body.patch:
            TypeAdapter(Grids).validate_python(body.patch["grids"])
        if "quickActions" in body.patch:
            TypeAdapter(QuickActions).validate_python(body.patch["quickActions"])
        if "widgetSettings" in body.patch:
            TypeAdapter(WidgetSettings).validate_python(body.patch["widgetSettings"])
        if "interfaceProfiles" in body.patch:
            snapshots = interface_adapter.validate_python(body.patch["interfaceProfiles"])
            if len({p.id for p in snapshots}) != len(snapshots):
                raise ValueError("duplicate interface profile")
        if "density" in body.patch and body.patch["density"] not in ("standard","compact","comfortable"):
            raise ValueError("unknown density")
        if "visual" in body.patch:
            Visual.model_validate(body.patch["visual"])
        if "dashboardSizes" in body.patch:
            TypeAdapter(WidgetSizes).validate_python(body.patch["dashboardSizes"])
        if "pageLayouts" in body.patch:
            TypeAdapter(PageLayouts).validate_python(body.patch["pageLayouts"])
        if "reminderTemplates" in body.patch:
            templates = TypeAdapter(Annotated[list[ReminderTemplate],Field(max_length=24)]).validate_python(body.patch["reminderTemplates"])
            if len({t.name for t in templates}) != len(templates):
                raise ValueError("duplicate reminder template")
        if "cardLayouts" in body.patch:
            TypeAdapter(CardLayouts).validate_python(body.patch["cardLayouts"])
        if "navigation" in body.patch:
            TypeAdapter(Navigation).validate_python(body.patch["navigation"])
        if "recentColors" in body.patch:
            TypeAdapter(Annotated[list[Hex], Field(max_length=8)]).validate_python(body.patch["recentColors"])
        if "colors" in body.patch:
            TypeAdapter(Colors).validate_python(body.patch["colors"])
        if "savedThemes" in body.patch:
            library = TypeAdapter(Annotated[list[SavedTheme], Field(max_length=24)]).validate_python(body.patch["savedThemes"])
            if len({t.name for t in library}) != len(library):
                raise ValueError("duplicate theme name")
        if "theme" in body.patch:
            theme_adapter.validate_python(body.patch["theme"])
        if "profiles" in body.patch:
            profiles = profiles_adapter.validate_python(body.patch["profiles"])
            ids = {profile.id for profile in profiles}
            if len(ids) != len(profiles) or body.patch.get("activeProfile") not in ids:
                raise ValueError("invalid profile selection")
        elif "activeProfile" in body.patch:
            raise ValueError("profile switch requires the profile list")
    except ValueError:
        raise HTTPException(422, "Configurazione workspace o tema non valida") from None
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(409,"Il server usa un archivio locale")
    changed=db.execute(text("""UPDATE nexus_sync SET preferences=preferences || CAST(:patch AS jsonb),
                         version=version+1 WHERE id=1 AND version=:version RETURNING 'cloud' AS mode, workspace, revision, preferences, version"""),
                         {"patch":patch,"version":body.version}).mappings().one_or_none()
    if changed is None:
        raise HTTPException(409,"Preferenze cambiate su un altro dispositivo. Rileggi prima di riprovare.")
    db.commit()
    return dict(changed)

from fastapi import Request, Response
from sqlalchemy import event

def guard_revision(request: Request, response: Response, db: Session = Depends(get_db)):
    expected = request.headers.get("X-Nexus-Revision")
    if expected is None or request.method in {"GET","HEAD","OPTIONS"} or db.get_bind().dialect.name != "postgresql":
        return
    row = db.execute(text("SELECT workspace, revision FROM nexus_sync WHERE id=1 FOR UPDATE")).one()
    if expected != f"{row.workspace}/{row.revision}":
        raise HTTPException(409,"Un altro dispositivo ha modificato i dati. Ricarica la sezione prima di salvare.")
    def before_commit(session):
        session.flush()
        revision=session.scalar(text("SELECT revision FROM nexus_sync WHERE id=1"))
        response.headers["X-Nexus-Revision"]=f"{row.workspace}/{revision}"
    event.listen(db,"before_commit",before_commit)
