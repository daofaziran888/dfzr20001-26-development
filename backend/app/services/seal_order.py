"""待验封口单领域服务：封口漏测/测得不合格的空态处置、替补换箱、补报测量与双向追溯。

核心业务规则：
1. 一张待验封口单只对应一个选定的实际箱；「漏测登记」（没有测量）与
   「不合格登记」（测得不合格）分别登记，同批其他正常箱继续能用。
2. 溯源码段激活必须关联有效的待验封口单，按该单当前有效箱的验收状态
   判断能否启用，并核对码段箱范围与当前实际箱一致。
3. 替补换箱逐笔留痕（原箱 → 替用箱），设备补报合格不改变已办替补；
   重复填写测量结果幂等，不额外激活任何码。
4. 从单据可顺查原始漏测与真正启用的箱，从箱可反查涉及的处置单据。
"""
from __future__ import annotations

import time
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 登记类型：没有测量 / 测得不合格，分别登记
KIND_MISSED = "漏测登记"
KIND_UNQUALIFIED = "不合格登记"
VALID_KINDS = (KIND_MISSED, KIND_UNQUALIFIED)

# 箱验收状态
ACCEPT_PENDING = "待验"
ACCEPT_QUALIFIED = "合格"
ACCEPT_UNQUALIFIED = "不合格"
VALID_RESULTS = (ACCEPT_QUALIFIED, ACCEPT_UNQUALIFIED)


class SealOrderService(BaseModuleService):
    MODULE = "seal_order"
    ENTITY = "待验封口单"
    OPERATION_TERM = "登记封口"
    LIST_FIELDS = ["包装批号", "箱号", "登记类型", "验收状态", "测量结果", "关联码段",
                   "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["包装批号", "箱号", "登记类型"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记封口": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    # ── 登记 ──

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        kind = values.get("登记类型", "")
        if kind not in VALID_KINDS:
            errors.append("登记类型必须是「漏测登记」（没有测量）或「不合格登记」（测得不合格）")
        packing_no = str(values.get("包装批号", "")).strip()
        box_no = str(values.get("箱号", "")).strip()
        if packing_no and box_no:
            holder = self._active_order_of_box(packing_no, box_no)
            if holder is not None:
                errors.append(
                    f"箱 {box_no} 已关联有效待验封口单 {holder.get('登记编号')}，"
                    "一张待验封口单只对应一个选定的实际箱")
        return errors

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, errors = super().create_entry(values)
        if entry is None:
            return None, errors
        kind = entry.get("登记类型")
        initial = ACCEPT_PENDING if kind == KIND_MISSED else ACCEPT_UNQUALIFIED
        # 空态处置初始化：原始箱留痕，验收状态按登记类型分别落态
        entry["原始箱号"] = str(entry.get("箱号", ""))
        entry["验收状态"] = initial
        entry["原箱验收状态"] = initial
        entry["替补记录"] = []
        entry["测量历史"] = []
        if not entry.get("登记编号"):
            entry["登记编号"] = f"SEAL-{int(entry['id']):04d}"
        if kind == KIND_UNQUALIFIED:
            entry["测量结果"] = f"箱{entry['原始箱号']}不合格"
            entry["测量历史"].append({
                "箱号": entry["原始箱号"], "结果": ACCEPT_UNQUALIFIED,
                "来源": "不合格登记", "时间": time.time(),
            })
        else:
            entry["测量结果"] = ""
        return entry, []

    # ── 设备补报测量结果 ──

    def report_measurement(self, order_id: int, result: str,
                           box_no: str | None = None,
                           request_id: str = "") -> tuple[dict[str, Any] | None, str]:
        """设备补报测量结果：更新验收状态；重复填写幂等，不额外激活任何码。"""
        if result not in VALID_RESULTS:
            return None, "测量结果必须是「合格」或「不合格」"
        order = store.find(self.MODULE, order_id)
        if order is None:
            return None, f"待验封口单 {order_id} 不存在"
        if order.get("status") == "已撤回":
            return None, "待验封口单已撤回，不能补报测量结果"

        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return order, f"幂等: {cached.get('message', '该补报已执行')}"

        target_box = str(box_no or order.get("原始箱号", "")).strip()
        history = order.setdefault("测量历史", [])
        # 幂等：同箱同结果已登记过，重复填写不再生效
        for m in history:
            if str(m.get("箱号")) == target_box and m.get("结果") == result:
                message = f"箱 {target_box} 的「{result}」结果已登记过，重复填写不再生效"
                if request_id:
                    store.record_idempotent(request_id, {"message": message})
                return order, message

        history.append({
            "箱号": target_box, "结果": result,
            "来源": "设备补报", "时间": time.time(),
        })
        # 补报当前有效箱 → 更新单验收状态；补报原始箱 → 仅恢复原箱资格，
        # 已办替补不回退（当前有效箱保持不动）
        if target_box == str(order.get("箱号", "")):
            order["验收状态"] = result
        if target_box == str(order.get("原始箱号", "")):
            order["原箱验收状态"] = result
        order["测量结果"] = f"箱{target_box}{result}"
        store.log_event(self.MODULE, order_id, "report_measurement",
                        {"box_no": target_box, "result": result})
        message = f"箱 {target_box} 补报测量结果：{result}"
        if request_id:
            store.record_idempotent(request_id, {"message": message})
        return order, message

    # ── 替补换箱 ──

    def substitute_box(self, order_id: int, new_box_no: str,
                       operator: str = "",
                       request_id: str = "") -> tuple[dict[str, Any] | None, str]:
        """替补换箱：把当前有效箱替换为已验合格的替用箱，逐笔留痕可溯。"""
        order = store.find(self.MODULE, order_id)
        if order is None:
            return None, f"待验封口单 {order_id} 不存在"
        if order.get("status") == "已撤回":
            return None, "待验封口单已撤回，不能办理替补"
        if order.get("status") != "已确认":
            return None, "待验封口单尚未确认生效，不能办理替补"

        new_box_no = str(new_box_no).strip()
        if not new_box_no:
            return None, "替用箱号不能为空"
        current_box = str(order.get("箱号", ""))
        if new_box_no == current_box:
            return None, f"箱 {new_box_no} 已是当前有效箱，无需替补"

        # 已启用码段的单不能再换箱，防止同一组码改挂别的实物
        bound = [r for r in store.rows("trace_code")
                 if r.get("seal_order_id") == order_id and r.get("status") == "已确认"]
        if bound:
            return None, "该待验封口单已启用溯源码段，不能再替补换箱"

        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return order, f"幂等: {cached.get('message', '该替补已执行')}"

        packing_no = order.get("包装批号", "")
        # 替用箱必须验收合格（正常箱默认合格，漏测/不合格箱须补测合格）
        acceptance = self.box_acceptance(packing_no, new_box_no)
        if acceptance != ACCEPT_QUALIFIED:
            return None, f"替用箱 {new_box_no} 验收状态为「{acceptance}」，不能作为替用箱"
        # 替用箱不能已被其他有效待验封口单占用
        holder = self._active_order_of_box(packing_no, new_box_no)
        if holder is not None and holder.get("id") != order_id:
            return None, (f"箱 {new_box_no} 已关联待验封口单 {holder.get('登记编号')}，"
                          "不能作为替用箱")

        seq = len(order.setdefault("替补记录", [])) + 1
        order["替补记录"].append({
            "序号": seq, "原箱": current_box, "替用箱": new_box_no,
            "操作人": operator, "时间": time.time(),
        })
        order["箱号"] = new_box_no
        order["验收状态"] = ACCEPT_QUALIFIED
        store.log_event(self.MODULE, order_id, "substitute_box",
                        {"from": current_box, "to": new_box_no, "operator": operator})
        message = (f"待验封口单 {order.get('登记编号')} 已办理第{seq}笔替补："
                   f"箱 {current_box} → 箱 {new_box_no}")
        if request_id:
            store.record_idempotent(request_id, {"message": message})
        return order, message

    # ── 箱级验收判定 ──

    def box_acceptance(self, packing_no: str, box_no: str) -> str:
        """箱级验收状态：有效单当前箱取单验收状态；有补测记录取最新结果；
        仅漏测未补测为待验；其余同批正常箱默认合格、继续能用。"""
        box_no = str(box_no).strip()
        orders = [o for o in store.rows(self.MODULE)
                  if o.get("包装批号") == packing_no and o.get("status") != "已撤回"]
        for o in orders:
            if str(o.get("箱号", "")) == box_no:
                return o.get("验收状态", ACCEPT_PENDING)
        latest = None
        for o in orders:
            for m in o.get("测量历史", []):
                if str(m.get("箱号")) == box_no:
                    latest = m
        if latest is not None:
            return latest.get("结果", ACCEPT_PENDING)
        for o in orders:
            if str(o.get("原始箱号", "")) == box_no:
                return o.get("原箱验收状态", ACCEPT_PENDING)
        return ACCEPT_QUALIFIED

    def _active_order_of_box(self, packing_no: str, box_no: str) -> dict[str, Any] | None:
        """查找当前占用该箱的有效（未撤回）待验封口单。"""
        box_no = str(box_no).strip()
        for o in store.rows(self.MODULE):
            if o.get("status") == "已撤回":
                continue
            if o.get("包装批号") == packing_no and str(o.get("箱号", "")) == box_no:
                return o
        return None

    # ── 双向追溯 ──

    def trace_seal_history(self, order_id: int) -> dict[str, Any] | None:
        """正向追溯：原始漏测 → 替补链 → 当前真正启用的箱与绑定码段。"""
        order = store.find(self.MODULE, order_id)
        if order is None:
            return None
        bound_codes = [
            {"id": r["id"], "登记编号": r.get("登记编号"), "绑定箱号": r.get("绑定箱号"),
             "起始码号": r.get("起始码号"), "结束码号": r.get("结束码号")}
            for r in store.rows("trace_code")
            if r.get("seal_order_id") == order_id and r.get("status") == "已确认"
        ]
        return {
            "order_id": order_id,
            "登记编号": order.get("登记编号"),
            "包装批号": order.get("包装批号"),
            "登记类型": order.get("登记类型"),
            "原始箱号": order.get("原始箱号"),
            "原箱验收状态": order.get("原箱验收状态"),
            "当前箱号": order.get("箱号"),
            "验收状态": order.get("验收状态"),
            "替补记录": list(order.get("替补记录", [])),
            "测量历史": list(order.get("测量历史", [])),
            "绑定码段": bound_codes,
        }

    def trace_box_history(self, packing_no: str, box_no: str) -> dict[str, Any]:
        """反向追溯：从箱查回涉及的待验封口单，以及各单真正启用的箱。"""
        box_no = str(box_no).strip()
        involved = []
        for o in store.rows(self.MODULE):
            if o.get("包装批号") != packing_no:
                continue
            roles = []
            if str(o.get("原始箱号", "")) == box_no:
                roles.append("原始漏测箱" if o.get("登记类型") == KIND_MISSED else "原始登记箱")
            if str(o.get("箱号", "")) == box_no:
                roles.append("当前有效箱")
            for s in o.get("替补记录", []):
                if str(s.get("替用箱")) == box_no and "替用箱" not in roles:
                    roles.append("替用箱")
                if str(s.get("原箱")) == box_no and "被替换箱" not in roles:
                    roles.append("被替换箱")
            for m in o.get("测量历史", []):
                if str(m.get("箱号")) == box_no and "补测箱" not in roles:
                    roles.append("补测箱")
            if roles:
                involved.append({
                    "order_id": o["id"],
                    "登记编号": o.get("登记编号"),
                    "status": o.get("status"),
                    "角色": roles,
                    "登记类型": o.get("登记类型"),
                    "原始箱号": o.get("原始箱号"),
                    "当前箱号": o.get("箱号"),
                    "验收状态": o.get("验收状态"),
                })
        return {
            "包装批号": packing_no,
            "箱号": box_no,
            "验收状态": self.box_acceptance(packing_no, box_no),
            "涉及单据": involved,
        }
