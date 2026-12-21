/* Structured source facts: the record the RFQ composer reads.
   A person may view it, edit an allow-listed field, confirm and resume, or turn
   a change to a completed artifact into a new revision. The server owns the
   hash and the actor; this screen never sends either. */
(function () {
  const LABELS = {
    "rfq_code": "Mã RFQ",
    "item": "Tên hàng",
    "item_description": "Mô tả hàng",
    "quantity": "Số lượng",
    "buyer": "Bên mua",
    "buyer_email": "Email bên mua",
    "payment_terms": "Điều kiện thanh toán",
    "specifications.back": "Thông số lưng",
    "specifications.armrests": "Thông số tay vịn",
    "specifications.minimum_load_kg": "Tải trọng tối thiểu (kg)",
    "specifications.minimum_warranty_months": "Bảo hành tối thiểu (tháng)",
    "specifications.assembly": "Lắp ráp",
    "delivery.address": "Địa chỉ giao",
    "delivery.deadline": "Hạn giao",
    "delivery.receiving_hours": "Giờ nhận",
    "delivery.timezone": "Múi giờ",
    "delivery.days": "Ngày nhận",
    "delivery.terms": "Điều kiện giao",
    "dates.planned_send": "Ngày dự kiến gửi",
    "dates.response_deadline": "Hạn nhận báo giá",
    "dates.response_deadline_time": "Giờ hạn nhận",
    "dates.validity_minimum": "Hiệu lực tối thiểu",
    "dates.payment_days": "Số ngày thanh toán",
    "budget.amount": "Ngân sách",
    "budget.note": "Ghi chú ngân sách",
    "approval.status": "Trạng thái duyệt",
    "approval.before_rfq.reviewer": "Người duyệt trước RFQ",
    "approval.before_purchase.finance_reviewer": "Người kiểm tra tài chính",
    "approval.before_purchase.purchase_approver": "Người duyệt mua",
    "approval.before_purchase.order_signer": "Người ký đơn hàng",
    "recipients": "Người nhận (JSON)",
    "quote_requirements": "Nội dung báo giá (JSON)",
    "approval.before_rfq.checks": "Kiểm tra trước RFQ (JSON)",
    "approval.before_purchase.checks": "Kiểm tra trước mua (JSON)"
  };
  const state = { taskId: null, initial: {}, paths: [], data: null, editKey: null, revisionKey: null, busy: false };

  function getPath(root, path) {
    let value = root;
    for (const part of String(path).split(".")) {
      if (!value || typeof value !== "object" || !(part in value)) return undefined;
      value = value[part];
    }
    return value;
  }
  function setPath(root, path, value) {
    const parts = String(path).split(".");
    let node = root;
    for (let i = 0; i < parts.length - 1; i += 1) {
      if (!node[parts[i]] || typeof node[parts[i]] !== "object") node[parts[i]] = {};
      node = node[parts[i]];
    }
    node[parts[parts.length - 1]] = value;
  }
  function label(path) {
    return state.data?.labels?.[path] || LABELS[path] || path.replaceAll(".", " · ").replaceAll("_", " ");
  }
  function stable(value) {
    return JSON.stringify(value);
  }
  function field(path, value) {
    const id = "sf-" + path.replaceAll(".", "-");
    const labelText = label(path);
    if (Array.isArray(value) || (value && typeof value === "object")) {
      return `<label class="field" style="display:block;margin-bottom:var(--space-8)"><span class="s">${esc(labelText)}</span><textarea class="ui-input" id="${esc(id)}" data-source-path="${esc(path)}" data-source-kind="json" rows="3">${esc(JSON.stringify(value ?? null, null, 2))}</textarea></label>`;
    }
    const kind = typeof value === "number" ? "number" : "text";
    const current = value === undefined || value === null ? "" : value;
    return `<label class="field" style="display:block;margin-bottom:var(--space-8)"><span class="s">${esc(labelText)}</span><input class="ui-input" id="${esc(id)}" data-source-path="${esc(path)}" data-source-kind="${kind}" type="${kind}" value="${esc(String(current))}" placeholder="Còn thiếu — nhập giá trị"></label>`;
  }
  function render(data) {
    state.data = data;
    state.initial = JSON.parse(JSON.stringify(data.facts || {}));
    state.paths = data.paths || [];
    const card = $("sourceFactsCard");
    if (!card) return;
    card.hidden = false;
    $("sourceFactsMeta").textContent = `v${data.revision || 1} · ${data.confirmed ? "đã xác nhận" : "chưa xác nhận"} · ${String(data.sha256 || "").slice(0, 12)}`;
    const history = $("sourceFactsHistory");
    if (history) {
      history.hidden = !data.previous_task_id;
      if (data.previous_task_id) {
        setHTML(
          "sourceFactsHistory",
          `Bản sửa của <a href="#/give/${esc(data.previous_task_id)}">${esc(data.previous_task_id)}</a>${data.revision_reason ? " · " + esc(data.revision_reason) : ""}. Bản cũ và file tải của nó vẫn giữ nguyên.`,
        );
      }
    }
    const problem = $("sourceFactsProblem");
    problem.hidden = !data.problem;
    problem.className = data.problem ? "notice warn" : "";
    problem.textContent = data.problem || "";
    const fields = state.paths
      .map((path) => field(path, getPath(state.initial, path)))
      .join("");
    setHTML(
      "sourceFactsFields",
      `${fields}<label class="field" style="display:block;margin-top:var(--space-8)"><span class="s">Lý do thay đổi (ít nhất 10 ký tự)</span><input class="ui-input" id="sourceFactsReason" maxlength="1000" placeholder="Ví dụ: khách hàng xác nhận lại số lượng và địa chỉ giao"></label>`,
    );
    const editable = data.editable === true;
    $("sourceFactsDraft").hidden = !editable;
    $("sourceFactsConfirm").hidden = !editable;
    $("sourceFactsRevise").hidden = data.can_revise !== true;
    $("sourceFactsDraft").disabled = !editable;
    $("sourceFactsConfirm").disabled = !editable;
    $("sourceFactsHint").textContent = editable
      ? "Chỉ các trường nguồn được phép mới được gửi. Máy chủ tự tính hash và ghi người xác nhận."
      : data.task_status === "needs_changes"
        ? `Người duyệt đã yêu cầu sửa${data.review_note ? ": " + data.review_note : ""}. Chỉnh dữ kiện nguồn bên dưới rồi tạo phiên bản mới; bản nháp cũ vẫn giữ nguyên.`
        : data.immutable
          ? "Artifact đã hoàn tất là bất biến. Tạo phiên bản mới để sửa nguồn mà vẫn giữ bản cũ."
          : "Việc đang chạy hoặc đang chờ duyệt; dừng/hoàn tất trước khi sửa nguồn.";
  }
  function collect() {
    const patch = {};
    for (const input of document.querySelectorAll("[data-source-path]")) {
      const path = input.dataset.sourcePath;
      const original = getPath(state.initial, path);
      let value;
      try {
        if (input.dataset.sourceKind === "json") {
          value = JSON.parse(input.value);
        } else if (input.dataset.sourceKind === "number") {
          const raw = String(input.value).trim();
          value = raw === "" ? null : Number(raw);
          if (value !== null && !Number.isFinite(value)) {
            throw new Error("giá trị không phải là số hợp lệ");
          }
        } else {
          value = input.value;
        }
      } catch (error) {
        const kind = input.dataset.sourceKind === "json" ? "JSON" : "Dữ liệu";
        throw new Error(`${kind} không hợp lệ ở ${label(path)}: ${error.message}`);
      }
      if (stable(value) !== stable(original)) setPath(patch, path, value);
    }
    return patch;
  }
  function idempotencyKey() {
    return (crypto.randomUUID && crypto.randomUUID()) || `sf-${Date.now()}-${Math.random()}`;
  }
  function messageOf(payload, fallback) {
    const detail = payload?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length && typeof detail[0]?.msg === "string") {
      return detail[0].msg;
    }
    if (detail && typeof detail === "object") {
      if (typeof detail.message === "string") return detail.message;
      if (typeof detail.reason === "string") return detail.reason;
    }
    if (typeof payload?.error?.message === "string") return payload.error.message;
    if (typeof payload?.message === "string") return payload.message;
    return fallback;
  }
  async function send(method, url, body, key) {
    let response;
    try {
      response = await fetch(API + url, {
        method,
        headers: authHeaders({ "Content-Type": "application/json", "Idempotency-Key": key }),
        body: JSON.stringify(body),
      });
    } catch (error) {
      throw new Error(`Không kết nối được máy chủ. Bản nháp chưa được gửi; thử lại an toàn. ${error.message}`);
    }
    const text = await response.text();
    let payload = {};
    try {
      payload = text ? JSON.parse(text) : {};
    } catch (error) {
      throw new Error(`Máy chủ trả về dữ liệu không đọc được (${response.status}).`);
    }
    if (!response.ok) throw new Error(messageOf(payload, response.statusText));
    return payload;
  }
  async function submit(confirm) {
    if (state.busy) return;
    const reason = $("sourceFactsReason")?.value.trim() || "";
    if (reason.length < 10) return toast("Nhập lý do thay đổi ít nhất 10 ký tự.", true);
    let patch;
    try {
      patch = collect();
    } catch (error) {
      return toast(error.message, true);
    }
    if (!Object.keys(patch).length && !confirm) {
      return toast("Chưa có trường nguồn nào thay đổi. Bấm Xác nhận để giữ nguyên bản nháp.", true);
    }
    if (!state.data?.sha256) return toast("Chưa tải được hash nguồn; tải lại trang trước khi lưu.", true);
    const button = confirm ? $("sourceFactsConfirm") : $("sourceFactsDraft");
    state.busy = true;
    button.disabled = true;
    if (!state.editKey) state.editKey = idempotencyKey();
    try {
      const result = await send(
        "PUT",
        `/tasks/${encodeURIComponent(state.taskId)}/source-facts`,
        {
          facts: patch,
          reason,
          confirm,
          expected_sha256: state.data.sha256,
          expected_revision: state.data.revision,
        },
        state.editKey,
      );
      state.editKey = null;
      if (!result.confirmed && result.problem) toast(result.problem, true);
      else toast(confirm ? "Đã xác nhận nguồn và tiếp tục." : "Đã lưu bản nháp nguồn.");
      location.reload();
    } catch (error) {
      toast(error.message, true);
    } finally {
      state.busy = false;
      button.disabled = false;
    }
  }
  async function revise() {
    if (state.busy) return;
    const reason = $("sourceFactsReason")?.value.trim() || "";
    if (reason.length < 10) return toast("Nhập lý do thay đổi ít nhất 10 ký tự.", true);
    let patch;
    try {
      patch = collect();
    } catch (error) {
      return toast(error.message, true);
    }
    if (!Object.keys(patch).length) return toast("Chưa có trường nguồn nào thay đổi.", true);
    if (!state.data?.sha256) return toast("Chưa tải được hash nguồn; tải lại trang trước khi tạo phiên bản.", true);
    const button = $("sourceFactsRevise");
    state.busy = true;
    button.disabled = true;
    if (!state.revisionKey) state.revisionKey = idempotencyKey();
    try {
      const created = await send(
        "POST",
        `/tasks/${encodeURIComponent(state.taskId)}/source-fact-revisions`,
        {
          facts: patch,
          reason,
          confirm: true,
          expected_sha256: state.data.sha256,
          expected_revision: state.data.revision,
        },
        state.revisionKey,
      );
      state.revisionKey = null;
      toast("Đã tạo phiên bản nguồn mới; artifact cũ được giữ nguyên.");
      location.hash = `#/give/${encodeURIComponent(created.id)}`;
    } catch (error) {
      toast(error.message, true);
    } finally {
      state.busy = false;
      button.disabled = false;
    }
  }
  async function task(taskId) {
    const card = $("sourceFactsCard");
    if (card) card.hidden = true;
    if (state.taskId !== taskId) {
      state.editKey = null;
      state.revisionKey = null;
      state.busy = false;
    }
    state.taskId = taskId;
    try {
      const data = await apiGet(`/tasks/${encodeURIComponent(taskId)}/source-facts`);
      render(data);
      const draft = $("sourceFactsDraft");
      const confirm = $("sourceFactsConfirm");
      const reviseButton = $("sourceFactsRevise");
      if (draft) draft.onclick = () => submit(false);
      if (confirm) confirm.onclick = () => submit(true);
      if (reviseButton) reviseButton.onclick = revise;
    } catch (error) {
      if (card) card.hidden = true;
      if (!/no structured source facts|404/i.test(String(error.message))) {
        console.warn("source facts unavailable", error);
      }
    }
  }
  window.SourceFactsUI = { task };
})();
