"""FastAPI surface for lid/body kit pairing and delivered-batch label editions.

Two feature areas share the same SQLite ledger:

* the original trial-order workflow that produces a delivery (交付单), whose
  paired lid/body numbers are the first-edition (首版) label numbers;
* label re-issuance (换签) for delivered batches: a complete relabel sheet is
  validated per label class (lid labels and body labels each unique) and, on
  success, issues a new label edition (版) that can be reprinted as a whole
  booklet; and old-receipt lookup (旧票查件) that matches the two ticket
  numbers only when they were paired on the same row of the same edition.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Path as ApiPath, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from .store import RelabelError, Store

DEFAULT_DB_PATH = os.environ.get("DB_PATH", "data/pairs.db")


class CandidatePair(BaseModel):
    lid_id: str = Field(min_length=1, max_length=200)
    body_id: str = Field(min_length=1, max_length=200)


class CreateBatchRequest(BaseModel):
    pairs: list[CandidatePair] = Field(
        min_length=1,
        description="盖身对候选，已按尺寸筛好。",
    )
    size_class: str | None = Field(
        default=None,
        max_length=100,
        description="可选：这批候选所属的尺寸档，仅作记录。",
    )


class ReportRequest(BaseModel):
    lid_id: str = Field(min_length=1, max_length=200)
    body_id: str = Field(min_length=1, max_length=200)
    result: str = Field(description="'pass' 或 'fail'")

    @field_validator("result")
    @classmethod
    def _result_value(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"pass", "fail"}:
            raise ValueError("result must be 'pass' or 'fail'")
        return value


class LabelAssignment(BaseModel):
    """One physical piece's new label, keyed by its original piece number."""

    piece_kind: Literal["lid", "body"] = Field(
        description="件类：lid=盖件（盖签），body=器身件（器身签）。同类件可互换。"
    )
    original_no: str = Field(min_length=1, max_length=200, description="原件号（交付单上的原编号）。")
    label_no: str = Field(min_length=1, max_length=200, description="换后贴在该原件上的标签号（盖号/器身号）。")

    @field_validator("original_no", "label_no")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("编号不能为空白")
        return value


class RelabelRequest(BaseModel):
    """成批换签单：一次提交整册全部件的换签结果，成功后出新版。"""

    operator: str | None = Field(default=None, max_length=100, description="仓管/经办人。")
    note: str | None = Field(default=None, max_length=500, description="换签事由，如门店退件换签。")
    assignments: list[LabelAssignment] = Field(
        min_length=1,
        max_length=2000,
        description=(
            "整册换签明细：必须覆盖该交付单的全部盖件与器身件，每件一条，"
            "按原件号指定新标签号。盖签、器身签分别查重，任一重号则整笔退回。"
        ),
    )


class SwapLabelsRequest(BaseModel):
    """同类两件互换当前标签（仓管最常用的“互换标签”操作）。"""

    piece_kind: Literal["lid", "body"] = Field(description="互换的件类：lid=盖签之间，body=器身签之间。")
    original_no_a: str = Field(min_length=1, max_length=200, description="第一件原件号。")
    original_no_b: str = Field(min_length=1, max_length=200, description="第二件原件号。")
    operator: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("original_no_a", "original_no_b")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("原件号不能为空白")
        return value


def get_store(request: Request) -> Store:
    return request.app.state.store


StoreDep = Annotated[Store, Depends(get_store)]


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(path)
        try:
            yield
        finally:
            app.state.store.close()

    app = FastAPI(
        title="瓷器盖身配套与换签查件服务",
        description=(
            "瓷器盖身配套 + 已交付批次标签版册服务。\n\n"
            "**配套交付（原有流程）**：建批（候选对）→ 自动开试合单 → 逐对报通过/失败 "
            "→ 领单 → 收齐后按实测重新配 → 交付。交付单上的盖号/器身号即首版标签。\n\n"
            "**换签（新增）**：仓管按原件号成批提交整册换签；盖签、器身签各自查重，"
            "换完有重号则整笔退回；成功后生成新版，可按版号查整册重印，也可用"
            "同类互换接口直接交换两件同类标签。\n\n"
            "**旧票查件（新增）**：柜台用票面盖号+器身号查原套件，只认同一版里曾配在一起"
            "的标签；票面带版号则只查该版，不带则查各版。唯一命中返回原件号与当前标签，"
            "多命中列出各套及版号供翻票，无命中提示“查无此套”。"
        ),
        version="1.1.0",
        lifespan=lifespan,
    )

    @app.exception_handler(RelabelError)
    async def relabel_error_handler(request: Request, exc: RelabelError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "message": exc.message,
                    "rollback": True,
                    "errors": exc.errors,
                }
            },
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["ops"])
    def health() -> dict:
        return {"status": "ok"}

    @app.post("/batches", status_code=201, tags=["batches"])
    def create_batch(body: CreateBatchRequest, store: StoreDep) -> dict:
        return store.create_batch([(p.lid_id, p.body_id) for p in body.pairs])

    @app.get("/batches", tags=["batches"])
    def list_batches(store: StoreDep) -> list[dict]:
        return store.list_batches()

    @app.get("/batches/{batch_id}", tags=["batches"])
    def get_batch(
        store: StoreDep,
        batch_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        try:
            return store.get_batch(batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/trial-orders/{order_id}", tags=["trial orders"])
    def get_order(
        store: StoreDep,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        try:
            return store.get_order(order_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/trial-orders/{order_id}/report", tags=["trial orders"])
    def report(
        store: StoreDep,
        body: ReportRequest,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """报一对的实测结果。

        同一张单、同一对再次上报时返回第一次入账的结果（`duplicate: true`），
        不会覆盖首次结论。单上所有对都收齐后，单据状态变成 `complete`。
        """
        try:
            return store.report(order_id, body.lid_id, body.body_id, body.result)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/trial-orders/{order_id}/claim", tags=["trial orders"])
    def claim(
        store: StoreDep,
        order_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """领单。

        单还没收齐：发回原单（`outcome: resume_order`）。收齐：按实测重新配，
        要么交付（`outcome: delivered`），要么再开一张试合单（`outcome: new_trial_order`）。
        已处理过的单重复领取不会推进流程（`outcome: already_claimed`）。
        """
        try:
            return store.claim(order_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------- deliveries & editions

    @app.get("/deliveries", tags=["deliveries 交付单"], summary="列出全部交付单")
    def list_deliveries(store: StoreDep) -> list[dict]:
        """交付单列表，附带每张单的标签版数与最新版号。"""
        return store.list_deliveries()

    @app.get(
        "/deliveries/{delivery_id}",
        tags=["deliveries 交付单"],
        summary="查交付单（含原编号与各版标签册）",
    )
    def get_delivery(
        store: StoreDep,
        delivery_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """交付单详情：`pairs` 仍是交付时的原盖号/器身号；`label_versions` 为各版摘要，
        `latest_label_version` 为最新整册。"""
        try:
            return store.get_delivery(delivery_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/deliveries/{delivery_id}/label-versions",
        status_code=201,
        tags=["label versions 换签版册"],
        summary="成批换签：提交整册并出新版",
    )
    @app.post(
        "/deliveries/{delivery_id}/relabel",
        status_code=201,
        tags=["label versions 换签版册"],
        summary="成批换签（/relabel 别名）",
    )
    def create_label_version(
        body: RelabelRequest,
        store: StoreDep,
        delivery_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """仓管按原件号成批换签。

        请求必须是该交付单的**整册**结果：全部盖件、器身件各一条，按 `original_no`
        指定新 `label_no`（同类件之间可任意互换）。服务端对盖签号、器身签号分别查重，
        并校验原件号齐全且属于本单；任何不通过都会返回 409 且整笔回滚（不生成新版）。
        成功返回新版完整册（含 `version_no` / `version_code`）。
        """
        try:
            return store.create_relabel(
                delivery_id,
                [item.model_dump() for item in body.assignments],
                operator=body.operator,
                note=body.note,
                source="relabel",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post(
        "/deliveries/{delivery_id}/swap-labels",
        status_code=201,
        tags=["label versions 换签版册"],
        summary="同类两件互换标签（直接出新版）",
    )
    def swap_labels(
        body: SwapLabelsRequest,
        store: StoreDep,
        delivery_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """把同一类（同为盖件或同为器身件）两个原件在最新版上的标签互换，生成新版。

        互换结果同样经过整册查重与全覆盖校验；有重号则整笔退回。
        """
        try:
            return store.swap_piece_labels(
                delivery_id,
                body.piece_kind,
                body.original_no_a,
                body.original_no_b,
                operator=body.operator,
                note=body.note,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/deliveries/{delivery_id}/label-versions",
        tags=["label versions 换签版册"],
        summary="列出交付单的全部版次",
    )
    def list_label_versions(
        store: StoreDep,
        delivery_id: Annotated[str, ApiPath(min_length=1)],
    ) -> list[dict]:
        try:
            return store.list_label_versions(delivery_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/deliveries/{delivery_id}/label-versions/{version_no}",
        tags=["label versions 换签版册"],
        summary="按版号查整册（重印）",
    )
    def get_label_version_by_no(
        store: StoreDep,
        delivery_id: Annotated[str, ApiPath(min_length=1)],
        version_no: Annotated[int, ApiPath(ge=1)],
    ) -> dict:
        """按交付单内版号（1=首版）取整册标签，供仓管整册重印。"""
        try:
            return store.get_label_version(delivery_id=delivery_id, version_no=version_no)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/label-versions/{version_code}",
        tags=["label versions 换签版册"],
        summary="按全局版号/版本ID查整册（重印）",
    )
    def get_label_version_by_code(
        store: StoreDep,
        version_code: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        """按票面/册上的全局版号 `version_code`（或 `version_id`）取整册。"""
        try:
            return store.get_label_version(version_code=version_code)
        except KeyError:
            try:
                return store.get_label_version(version_id=version_code)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Batch-scoped aliases: the feature is framed on delivered batches, and a
    # delivered batch has exactly one delivery note in this ledger.
    @app.post(
        "/batches/{batch_id}/label-versions",
        status_code=201,
        tags=["label versions 换签版册"],
        summary="按批次成批换签（批次别名）",
    )
    @app.post(
        "/batches/{batch_id}/relabel",
        status_code=201,
        tags=["label versions 换签版册"],
        summary="按批次成批换签（/relabel 别名）",
    )
    def create_batch_label_version(
        body: RelabelRequest,
        store: StoreDep,
        batch_id: Annotated[str, ApiPath(min_length=1)],
    ) -> dict:
        try:
            delivery_id = store.delivery_id_for_batch(batch_id)
            return store.create_relabel(
                delivery_id,
                [item.model_dump() for item in body.assignments],
                operator=body.operator,
                note=body.note,
                source="relabel",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get(
        "/batches/{batch_id}/label-versions/{version_no}",
        tags=["label versions 换签版册"],
        summary="按批次+版号查整册（批次别名）",
    )
    def get_batch_label_version(
        store: StoreDep,
        batch_id: Annotated[str, ApiPath(min_length=1)],
        version_no: Annotated[int, ApiPath(ge=1)],
    ) -> dict:
        try:
            delivery_id = store.delivery_id_for_batch(batch_id)
            return store.get_label_version(delivery_id=delivery_id, version_no=version_no)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------- old-ticket lookup

    @app.get(
        "/lookup",
        tags=["kit lookup 旧票查件"],
        summary="用票面盖号+器身号查原套件",
    )
    @app.get(
        "/kits/lookup",
        tags=["kit lookup 旧票查件"],
        summary="用票面盖号+器身号查原套件（别名）",
    )
    def lookup_kits(
        store: StoreDep,
        lid_no: Annotated[
            str, Query(min_length=1, max_length=200, description="票面盖号（盖签两件号码之一）")
        ],
        body_no: Annotated[
            str, Query(min_length=1, max_length=200, description="票面器身号（器身签两件号码之一）")
        ],
        version_no: Annotated[
            int | None, Query(ge=1, description="票面上的版号（交付单内序号）；不传则查各版")
        ] = None,
        version_code: Annotated[
            str | None, Query(max_length=100, description="票面上的全局版号；精确到该版")
        ] = None,
        delivery_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    ) -> dict:
        """柜台旧票查件。

        * 只认**同一版同一行**里曾配在一起的盖签号+器身签号；
        * 给了 `version_no`/`version_code` 就只查那一版，否则查全部版次；
        * 唯一命中 `outcome=unique`：返回 `kit.original_lid_no/original_body_no`（原件号）
          与 `kit.current_labels`（最新版当前标签）；
        * 多条命中 `outcome=multiple`：`matches` 列出各套原件号及相应版号，供翻票；
        * 无命中 `outcome=none`，`message` 为“查无此套……”。
        """
        return store.lookup_kits(
            lid_no,
            body_no,
            version_no=version_no,
            version_code=version_code,
            delivery_id=delivery_id,
        )

    return app


app = create_app()
