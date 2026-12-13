"""门户交付物上传的本地硬约束（与 Valeo 门户实际行为对齐）。

门户端规则（2026-12 实页核对，见 docs/门户事项研究.md）：
- 附件单文件上限 10 MB：页面 JS 判断 ``files[0].size > 10000000`` 直接拦下；
- 评论 ``subComments`` 必填，保存/提交都会先校验；
- 提交走 ``setNavigationField('submit')`` 后事项即锁定：页面变只读，
  没有再次提交、也没有撤回入口。

本模块把这三点固化成可测试的纯函数，供将来的上传流程在**发请求前**先拦一遍；
现在不产生任何网络请求，只做校验，避免"以为传上去了、其实被门户拒掉"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

#: 门户 JS 里的硬上限：10 MB = 10,000,000 字节（不是 10 MiB）
MAX_UPLOAD_BYTES = 10_000_000

#: 门户接受且项目里常见的附件扩展名（仅用于提前提示，不阻塞其它类型）
COMMON_SUFFIXES = {
    ".pdf", ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt",
    ".csv", ".txt", ".png", ".jpg", ".jpeg", ".zip", ".7z",
}


@dataclass
class DeliverableState:
    """一条交付物在本地记录的状态，用于阻止重复提交。"""

    item_id: str
    submitted: bool = False
    attachments: list[str] = field(default_factory=list)

    def can_attach(self) -> bool:
        """已提交的事项不允许再加/换附件。"""
        return not self.submitted

    def can_submit(self) -> bool:
        """只允许提交一次；提交后不可撤回。"""
        return not self.submitted


def check_upload(path: str | Path, state: DeliverableState) -> tuple[bool, str]:
    """上传前校验。返回 (是否允许, 不能上传的原因)。

    只在本地判断，不联网、不改状态。
    """
    p = Path(path)
    if not state.can_attach():
        return False, "该事项已提交并锁定，不能再上传附件（门户不支持重复提交/撤回）"
    if not p.is_file():
        return False, f"文件不存在：{p.name}"
    size = p.stat().st_size
    if size <= 0:
        return False, f"文件是空的：{p.name}"
    if size > MAX_UPLOAD_BYTES:
        return False, (f"{p.name} 有 {size / 1_000_000:.1f} MB，"
                       f"超过门户 10 MB 上限（{MAX_UPLOAD_BYTES} 字节）")
    return True, ""


def check_comment(text: str) -> tuple[bool, str]:
    """提交/保存时门户强制要求评论非空。"""
    if not str(text or "").strip():
        return False, "提交前必须填写评论：门户会提示 Comments are mandatory"
    return True, ""
