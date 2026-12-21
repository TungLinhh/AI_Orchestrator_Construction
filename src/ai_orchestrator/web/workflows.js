/* Business workflow evidence is read from the durable task tree. */
const BusinessWorkflows = (() => {
  const {
    L,
    page,
    paint,
    body,
    card,
    fields,
    record,
    details,
    table,
    link,
    badge,
    empty,
    form,
    input,
    area,
    select,
    wireForm,
  } = Management;
  function rubricRows(values) {
    return Object.keys(values).filter(k => /^rubric_key_\d+$/.test(k)).map(k => {
      const i = k.slice("rubric_key_".length);
      return {key: values[k], label: values["rubric_label_" + i] || "", max_points: Number(values["rubric_weight_" + i])};
    });
  }
  function rubricRow(row, index) {
    return `<div class="rubric-row" data-rubric-index="${index}"><input type="hidden" name="rubric_key_${index}" value="${esc(row.key)}">` + input(
      "rubric_label_" + index, L("Criterion", "Tiêu chí"), row.label || row.key,
      "text", "required maxlength=200",
    ) + input("rubric_weight_" + index, L("Points", "Điểm tối đa"), row.max_points,
      "number", "required min=1 max=100 step=1") +
      `<button type="button" class="btn" data-remove-rubric>${esc(L("Remove criterion", "Xóa tiêu chí"))}</button></div>`;
  }
  function rubricFields(v = {}) {
    const draft = rubricRows(v);
    const rows = draft.length ? draft : v.rubric_spec || [
      {key: "mechanical", label: L("Mechanical systems", "Hệ thống cơ"), max_points: 25},
      {key: "electrical", label: L("Electrical systems", "Hệ thống điện"), max_points: 25},
      {key: "coordination", label: L("Coordination", "Phối hợp"), max_points: 20},
      {key: "commissioning", label: L("Commissioning", "Chạy thử"), max_points: 15},
      {key: "hse", label: L("Health and safety", "An toàn"), max_points: 10},
      {key: "documentation", label: L("Documentation", "Hồ sơ"), max_points: 5},
    ];
    return `<fieldset class="rubric-editor"><legend>${esc(L("Role-specific assessment", "Tiêu chí đánh giá đúng vị trí"))}</legend><p>${esc(L("The initial criteria are an MEP example. Replace the names and weights for another position. Total 100 points; a person reviews the resulting rubric before CV scoring.", "Các tiêu chí ban đầu là mẫu MEP. Thay tên và trọng số đúng vị trí tuyển dụng. Tổng 100 điểm; người phụ trách duyệt rubric trước khi chấm CV."))}</p><div data-rubric-rows>${rows.map(rubricRow).join("")}</div><div class="btn-row"><button type="button" class="btn" data-add-rubric>${esc(L("Add criterion", "Thêm tiêu chí"))}</button><output data-rubric-total role="status"></output></div>` + input(
      "rubric_threshold", L("Shortlist threshold /100", "Ngưỡng shortlist /100"),
      v.rubric_threshold ?? 70, "number", "required min=0 max=100 step=1",
    ) + "</fieldset>";
  }
  function rubricValues(values) {
    const criteria = rubricRows(values);
    if (!criteria.length || criteria.length > 20 || criteria.reduce((sum, row) => sum + row.max_points, 0) !== 100)
      throw new Error(L("Use 1–20 criteria totalling exactly 100 points.", "Cần 1–20 tiêu chí với tổng đúng 100 điểm."));
    return {rubric_spec: criteria, rubric_threshold: Number(values.rubric_threshold)};
  }
  function wireRubricEditor(formId) {
    const editor = document.getElementById(formId)?.querySelector(".rubric-editor");
    if (!editor) return;
    const rows = editor.querySelector("[data-rubric-rows]");
    const add = editor.querySelector("[data-add-rubric]");
    function update() {
      const items = [...rows.querySelectorAll(".rubric-row")];
      const sum = items.reduce((total, row) => total + Number(row.querySelector('input[type="number"]').value), 0);
      editor.querySelector("[data-rubric-total]").textContent = L("Total: ", "Tổng: ") + sum + "/100";
      add.disabled = items.length >= 20;
      for (const row of items) {
        row.querySelector("[data-remove-rubric]").disabled = items.length <= 1;
        row.querySelector("[data-remove-rubric]").onclick = () => { row.remove(); update(); };
      }
    }
    add.onclick = () => {
      const indices = [...rows.querySelectorAll(".rubric-row")].map(row => Number(row.dataset.rubricIndex));
      const next = Math.max(-1, ...indices) + 1;
      const keys = new Set([...rows.querySelectorAll('input[type="hidden"]')].map(field => field.value));
      let keyIndex = next;
      while (keys.has("criterion_" + keyIndex)) keyIndex++;
      rows.insertAdjacentHTML("beforeend", rubricRow({key: "criterion_" + keyIndex, label: "", max_points: 1}, next));
      update();
    };
    editor.oninput = update;
    update();
  }
  async function render(r, guard) {
    paint(
      page(
        L("Business workflows", "Workflow nghiệp vụ"),
        L(
          "Recruitment by position through onboarding, then procurement. Each stage records evidence and required human reviews.",
          "Tuyển dụng theo vị trí đến onboarding, rồi procurement. Mỗi bước lưu chứng cứ và cổng duyệt của người.",
        ),
        [["workflows",L("Business workflows","Workflow nghiệp vụ"),"#/processes/workflows"],
         ["catalogue",L("Procedure catalogue","Danh mục quy trình"),"#/processes/catalogue"],
         ["hiring",L("Recruitment example","Quy trình tuyển dụng mẫu"),"#/processes/hiring"],
         ["definitions",L("Agent definitions","Định nghĩa agent"),"#/processes/definitions"],
         ["provision",L("Provision agent","Tạo agent"),"#/processes/provision"]],
        "workflows",
      ),
      guard,
    );
    const ctx = await apiGet("/console/context");
    if (!guard.current()) return;
    const selectedId =
      r.section === "overview" ? null : decodeRoutePart(r.section);
    if (!selectedId) {
      const rows = { items: [] };
      for (let offset = 0; ; offset += 100) {
        const batch = await apiGet("/workflows", { limit: 100, offset });
        if (!guard.current()) return;
        rows.items.push(...batch.items);
        if (offset + batch.items.length >= batch.total) break;
        if (!batch.items.length)
          throw new Error(
            L(
              "Refresh the changed workflow list.",
              "Làm mới danh sách workflow đã thay đổi.",
            ),
          );
      }
      body(
        card(
          L("Boss assigns a real recruitment", "Boss giao đợt tuyển thật"),
          form(
            "hiring-brief",
            input(
              "position",
              L("Position", "Vị trí"),
              "Kỹ sư MEP",
              "text",
              "required minlength=3",
            ) +
              input(
                "salary_min",
                L(
                  "Minimum monthly salary (VND)",
                  "Lương tháng tối thiểu (VND)",
                ),
                "",
                "number",
                "required min=1",
              ) +
              input(
                "salary_max",
                L("Maximum monthly salary (VND)", "Lương tháng tối đa (VND)"),
                "",
                "number",
                "required min=1",
              ) +
              input(
                "start_date",
                L("Expected start date", "Ngày dự kiến bắt đầu"),
                "",
                "date",
                "required",
              ) +
              select(
                "synthetic",
                L("Input provenance", "Nguồn dữ liệu"),
                [["false", L("Real business inputs", "Dữ liệu nghiệp vụ thật")], ["true", L("Fictional acceptance inputs — real review gates", "Dữ liệu nghiệm thu hư cấu — vẫn phải duyệt")]],
                "false",
              ) +
              rubricFields() +
              area(
                "boss_brief",
                L(
                  "Discipline, experience, location, responsibilities and acceptance criteria",
                  "Chuyên ngành, kinh nghiệm, địa điểm, trách nhiệm và điều kiện chấp nhận",
                ),
                "",
                "required minlength=20",
              ),
            L("Create a real recruitment", "Tạo đợt tuyển thật"),
            !ctx.can_administer,
            L(
              "One position per workflow. Creation does not start execution. Reviews require real human approval; interviews and onboarding require source evidence.",
              "Một vị trí mỗi workflow. Tạo xong chưa chạy. Các cổng chờ người duyệt thật; phỏng vấn và onboarding cần chứng cứ nguồn.",
            ),
          ),
        ) +
          ProcurementIntake.panel(ctx) +
          card(
            L(
              "Create an acceptance exercise",
              "Tạo lượt kiểm tra đầu đến cuối",
            ),
            `<p>${esc(L("Uses fictional inputs. MEP sends test CVs only to the connected mailbox itself. Human reviews, interviews and onboarding acknowledgements are explicitly simulated. A configured real model drafts the artifacts.", "Dùng dữ liệu hư cấu. MEP gửi CV thử về chính hộp thư đã kết nối. Duyệt của người, phỏng vấn và xác nhận onboarding được ghi rõ là mô phỏng. Model thật soạn và đánh giá sản phẩm."))}</p><div class="btn-row"><button class="btn" id="create-mep" ${ctx.can_administer ? "" : "disabled"}>${esc(L("Create MEP workflow", "Tạo workflow MEP"))}</button><button class="btn" id="create-procurement" ${ctx.can_administer ? "" : "disabled"}>${esc(L("Create procurement workflow", "Tạo workflow procurement"))}</button></div>`,
          ) +
          card(
            L("Recorded runs", "Các lượt đã ghi nhận"),
            rows.items.length
              ? table(
                  [
                    L("Work", "Công việc"),
                    L("Mode", "Chế độ"),
                    L("State", "Trạng thái"),
                  ],
                  rows.items.map((v) => [
                    link("#/processes/workflows/" + v.id, v.title),
                    badge(v.mode),
                    badge(v.status),
                  ]),
                )
              : empty(),
          ),
        guard,
      );
      ProcurementIntake.wire(ctx, guard);
      wireRubricEditor("hiring-brief");
      wireForm(
        "hiring-brief",
        async (values) => {
          const brief = Object.fromEntries(Object.entries(values).filter(([key]) => !key.startsWith("rubric_")));
          const rubric = rubricValues(values);
          // New non-MEP campaigns use neutral identifiers. Existing campaigns and
          // revisions keep their reviewed criterion IDs and evidence lineage.
          if (!String(values.position).toLowerCase().includes("mep"))
            rubric.rubric_spec = rubric.rubric_spec.map((row, index) => ({
              ...row,
              key: "criterion_" + index,
            }));
          const created = await apiPost("/workflows/hiring", {
            ...brief,
            ...rubric,
            synthetic: values.synthetic === "true",
            salary_min: Number(values.salary_min),
            salary_max: Number(values.salary_max),
          });
          if (guard.current()) go("#/processes/workflows/" + created.id);
        },
        guard,
      );
      for (const [button, kind] of [
        ["create-mep", "mep_hiring"],
        ["create-procurement", "procurement"],
      ]) {
        document.getElementById(button).onclick = async () => {
          document.getElementById(button).disabled = true;
          try {
            const created = await apiPost("/workflows/examples", { kind });
            go("#/processes/workflows/" + created.id);
          } catch (err) {
            toast(err.message, true);
            if (guard.current())
              document.getElementById(button).disabled = false;
          }
        };
      }
      return;
    }
    let refreshTimer = null,
      feedbackDraft = "",
      revisionDraft = null,
      procurementRevisionDraft = null;
    const formDrafts = new Map();
    function deferForEditing() {
      if (
        !document.activeElement?.closest("form") ||
        !document
          .getElementById("managementBody")
          ?.contains(document.activeElement)
      )
        return false;
      refreshTimer = setTimeout(() => {
        if (guard.current()) refresh().catch((err) => toast(err.message, true));
      }, 10000);
      return true;
    }
    async function refresh({ force = false } = {}) {
      if (refreshTimer) clearTimeout(refreshTimer);
      const revisionForm = document.getElementById("workflow-revision");
      const procurementForm = document.getElementById("procurement-intake");
      if (!force && deferForEditing()) return;
      if (procurementForm?.intakeDraft)
        procurementRevisionDraft = procurementForm.intakeDraft();
      if (revisionForm)
        revisionDraft = Object.fromEntries(new FormData(revisionForm));
      for (const id of [
        "workflow-evidence",
        "workflow-feedback-answer",
        "workflow-feedback-confirm",
        "workflow-correction",
        "workflow-supplement",
      ]) {
        const form = document.getElementById(id);
        if (form)
          formDrafts.set(id, {
            scope: form.dataset.draftScope,
            values: Object.fromEntries(new FormData(form)),
          });
      }
      const draftInput = document
        .getElementById("workflow-feedback")
        ?.querySelector("textarea");
      if (draftInput) feedbackDraft = draftInput.value;
      const h = await apiGet(`/workflows/${encodeURIComponent(selectedId)}`);
      if (!guard.current()) return;
      if (!force && deferForEditing()) return;
      const canRun =
        !h.waiting &&
        !h.correction &&
        !h.requested_input &&
        !h.control?.paused &&
        !["completed", "failed", "canceled", "expired"].includes(h.status);
      const intake = h.stages.find((s) => s.key === "cv_intake");
      const candidates = h.stages.find((s) => s.key === "scoring");
      const names = new Map(
        (intake?.output?.cvs || []).map((cv) => [cv.candidate_id, cv.filename]),
      );
      const scoreTable = candidates?.output?.candidates?.length
        ? card(
            L("CV scores with source evidence", "Điểm CV và căn cứ nguồn"),
            table(
              [
                L("CV", "CV"),
                L("Score / 100", "Điểm / 100"),
                L("Recommendation", "Đề xuất"),
              ],
              candidates.output.candidates.map((c) => [
                esc(names.get(c.candidate_id) || c.candidate_id),
                esc(c.score),
                esc(c.recommendation),
              ]),
            ) +
              candidates.output.candidates
                .map((c) =>
                  details(names.get(c.candidate_id) || c.candidate_id, c),
                )
                .join(""),
          )
        : "";
      const active = h.stages.find((stage) => stage.status !== "completed");
      const isHiring = h.kind === "mep_hiring";
      const handoverStage = isHiring ? "onboarding_plan" : "delivery";
      const journeyStep =
        active?.key === "brief"
          ? "brief"
          : !active ||
              (isHiring
                ? active.key.startsWith("onboarding")
                : ["delivery", "three_way_match", "close"].includes(active.key))
            ? "handover"
            : active.status === "waiting_for_approval"
              ? "reviews"
              : "campaign";
      const journey = `<nav class="campaign-journey" aria-label="${esc(L("Workflow journey", "Luồng công việc"))}">${[
        ["brief", L("1 · Boss brief", "1 · Brief của Boss"), "brief"],
        [
          "campaign",
          L("2 · Follow progress", "2 · Theo dõi tiến độ"),
          "stages",
        ],
        ["reviews", L("3 · Decisions", "3 · Việc cần duyệt"), "decisions"],
        [
          "handover",
          isHiring
            ? L("4 · Onboarding", "4 · Hồ sơ onboarding")
            : L("4 · Delivery & matching", "4 · Giao nhận & đối chiếu"),
          handoverStage,
        ],
      ]
        .map(
          ([key, label, anchor]) =>
            `<a href="#/processes/workflows/${h.id}" data-campaign-anchor="${anchor}" ${key === journeyStep ? 'aria-current="step"' : ""}>${esc(label)}</a>`,
        )
        .join("")}</nav>`;
      body(
        journey +
          `<div class="campaign-progress" role="group" aria-label="${h.completed} / ${h.total}"><span style="width:${Math.round((h.completed / Math.max(h.total, 1)) * 100)}%"></span></div>` +
          `<div class="btn-row">${link("#/processes/workflows", L("All workflows", "Tất cả workflow"))}${link("#/give/" + h.id, L("Open task tree and events", "Mở cây task và sự kiện"))}${link("#/work/approvals", L("Human approval inbox", "Hộp thư cần người duyệt"))}<button class="btn" id="workflow-run" ${ctx.can_administer && canRun ? "" : "disabled"}>${esc(L("Run / resume workflow", "Chạy / tiếp tục workflow"))}</button><button class="btn sm" id="workflow-download">${esc(L("Download recorded artifacts", "Tải hồ sơ đã tạo"))}</button><button class="btn sm" id="workflow-refresh">${esc(L("Refresh evidence", "Cập nhật chứng cứ"))}</button></div>` +
          card(
            h.title,
            fields([
              [L("Exact run", "Lượt chính xác"), h.id],
              [L("Mode", "Chế độ"), h.mode],
              [L("State", "Trạng thái"), h.status],
              [L("Current reason", "Lý do hiện tại"), h.error || "—"],
              [
                L("Completed stages", "Bước hoàn thành"),
                h.completed + " / " + h.total,
              ],
              [
                L("Real / fake model calls", "Lượt model thật / giả"),
                h.evidence.real_model_calls +
                  " / " +
                  h.evidence.fake_model_calls,
              ],
              [
                L("Recorded events / audits", "Sự kiện / audit đã ghi"),
                h.evidence.events + " / " + h.evidence.audits,
              ],
            ]) +
              `<p>${esc(h.synthetic && h.mode !== "simulation" ? L("FICTIONAL INPUTS: review gates remain required; this run does not authorize hiring a real person.", "DỮ LIỆU HƯ CẤU: vẫn cần duyệt từng cổng; lượt này không cho phép tuyển người thật.") : h.mode === "simulation" ? L("SIMULATION: no real person approved, no real candidate was hired and no production purchase was issued.", "MÔ PHỎNG: chưa có người duyệt thật, chưa tuyển người thật và chưa phát hành mua hàng production.") : L("Live: mandatory reviews await real human decisions.", "Luồng thật: các cổng bắt buộc chờ quyết định của người."))}</p>` +
              details(
                L(
                  "O-Nexus procedure references",
                  "Tham chiếu quy trình O-Nexus",
                ),
                h.sources,
              ),
          ) +
          `<div class="campaign-workspace"><aside class="campaign-controls" aria-label="${esc(L("Campaign controls", "Điều khiển campaign"))}">` +
          card(
            L("Next step", "Bước tiếp theo"),
            `<div id="campaign-decisions">${active ? `<p><b>${esc(active.title)}</b> ${badge(active.status)}</p>${link("#/give/" + active.id, L("Open the work and evidence", "Mở công việc và chứng cứ"))}` : `<p>${esc(isHiring ? L("Campaign complete; review the recorded onboarding handover below.", "Đợt tuyển hoàn thành; xem hồ sơ bàn giao onboarding bên dưới.") : L("Procurement complete; review delivery records and the three-way match below.", "Quy trình mua sắm hoàn thành; xem hồ sơ giao nhận và đối chiếu ba bên bên dưới."))}</p>`}</div>`,
          ) +
          waitingPanel(h) +
          feedbackPanel(h, ctx) +
          receiptPanel(h, ctx) +
          revisionPanel(h, ctx, revisionDraft) +
          `</aside><div class="campaign-main">` +
          correctionPanel(h, ctx) +
          supplementPanel(h, ctx) +
          scoreTable +
          (h.mail_intake
            ? card(
                L("Receive CVs for this run", "Nhận CV cho đúng đợt này"),
                fields([
                  [
                    L("Mailbox", "Hộp thư"),
                    h.mail_intake.address || L("Not connected", "Chưa kết nối"),
                  ],
                  [
                    L("Required email subject", "Subject email cần có"),
                    h.mail_intake.subject,
                  ],
                  [L("Uploaded CVs", "CV đã tải lên"), h.mail_intake.manual_count || 0],
                ]) +
                  (h.mail_intake.manual_upload_allowed && ctx.can_approve
                    ? `<form id="workflow-cv-upload"><p>${esc(h.synthetic ? L("Synthetic campaign: upload fictional CVs only.", "Đợt thử nghiệm: chỉ tải CV hư cấu.") : L("Real campaign: upload authorized candidate data only.", "Đợt thực tế: chỉ tải dữ liệu ứng viên được phép sử dụng."))}</p><input type="file" id="workflow-cv-file" accept=".pdf,.docx,.txt" required><button type="submit" class="btn">${esc(L("Upload CV", "Tải CV lên"))}</button><p>${esc(L("Upload records the source only. Press Run / resume when all CVs are ready.", "Tải lên chỉ lưu nguồn. Bấm Chạy / tiếp tục khi đã đủ CV."))}</p><p id="workflow-cv-status" role="status"></p></form>`
                    : ""),
              )
            : "") +
          card(L("Result", "Kết quả"), record(h.summary)) +
          card(
            L("Complete ordered stage log", "Log đầy đủ theo thứ tự"),
            h.stages
              .map(
                (s, n) =>
                  `<div class="campaign-stage ${s.status === "completed" ? "is-complete" : s.id === active?.id ? "is-current" : ""}" id="campaign-stage-${esc(s.key)}"><h3>${n + 1}. ${esc(s.title)} ${badge(s.status)}</h3><div class="btn-row">${link("#/give/" + s.id, L("Task and execution evidence", "Task và chứng cứ thực thi"))}${s.owner_agent_id ? link("#/agent/" + s.owner_agent_id, L("Responsible agent", "Agent phụ trách")) : ""}${s.reused_from ? link("#/give/" + s.reused_from, L("Verified artifact reused from this task", "Sản phẩm đã kiểm chứng được dùng lại từ task này")) : ""}</div>${s.error ? `<details class="stage-error"><summary>${esc(L("Failure details", "Chi tiết lỗi"))} · ${esc(String(s.error).split("\n")[0].slice(0, 160))}</summary><pre class="readable-text">${esc(s.error)}</pre></details>` : ""}${details(L("Produced artifact", "Sản phẩm đã tạo"), s.output)}</div>`,
              )
              .join(""),
          ) +
          `</div></div>`,
        guard,
      );
      const cvUpload = document.getElementById("workflow-cv-upload");
      if (cvUpload) {
        cvUpload.onsubmit = async (event) => {
          event.preventDefault();
          const button = cvUpload.querySelector("button");
          const status = document.getElementById("workflow-cv-status");
          button.disabled = true;
          try {
            const file = document.getElementById("workflow-cv-file").files[0];
            if (!file) throw new Error(L("Choose a CV file", "Chọn tệp CV"));
            const data = new FormData();
            data.append("file", file);
            data.append("synthetic", String(h.synthetic === true));
            const response = await fetch(API + "/workflows/" + encodeURIComponent(h.id) + "/cvs", {
              method: "POST", headers: authHeaders(), body: data,
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error?.message || result.detail || result.message || L("Upload failed", "Tải lên thất bại"));
            status.textContent = L("Recorded CVs: ", "Đã lưu CV: ") + result.count + ". " + L("Press Run / resume when ready.", "Bấm Chạy / tiếp tục khi đã sẵn sàng.");
            document.getElementById("workflow-cv-file").value = "";
          } catch (error) {
            status.textContent = error.message;
          } finally {
            button.disabled = false;
          }
        };
      }
      const evidenceStage =
        h.mode === "live" &&
        h.stages.find(
          (s) =>
            s.status === "waiting_for_input" &&
            [
              "interview_technical",
              "interview_hr",
              "offer_acceptance",
              "onboarding_setup",
              "delivery",
            ].includes(s.key),
        );
      if (evidenceStage && !h.waiting && ctx.can_approve) {
        // Procurement delivery evidence is captured per awarded PO line so the
        // three-way match compares real quantities and prices, not a free blob.
        const poLines = h.stages.find((s) => s.key === "po")?.output?.lines || [];
        const deliveryFields =
          (poLines.length
            ? poLines
                .map(
                  (line, i) =>
                    `<div class="intake-line"><h4>${esc(line.material_id)} · ${esc(line.supplier_id)} — PO ${esc(line.quantity)} @ ${esc(line.unit_price)} VND</h4>` +
                    `<input type="hidden" name="delivery_supplier_${i}" value="${esc(line.supplier_id)}">` +
                    `<input type="hidden" name="delivery_material_${i}" value="${esc(line.material_id)}">` +
                    input(
                      `grn_qty_${i}`,
                      L("Received quantity (GRN)", "Số lượng nhận (GRN)"),
                      line.quantity,
                      "number",
                      "required min=0 step=0.001",
                    ) +
                    input(
                      `invoice_qty_${i}`,
                      L("Invoiced quantity", "Số lượng trên hóa đơn"),
                      line.quantity,
                      "number",
                      "required min=0 step=0.001",
                    ) +
                    input(
                      `invoice_price_${i}`,
                      L("Invoiced unit price (VND)", "Đơn giá hóa đơn (VND)"),
                      line.unit_price,
                      "number",
                      "required min=0 step=1",
                    ) +
                    `</div>`,
                )
                .join("")
            : `<p class="form-notice">${esc(L("Draft the PO before recording delivery.", "Cần lập PO trước khi ghi nhận giao hàng."))}</p>`);
        const container = document.createElement("div");
        container.innerHTML = card(
          L("Supply the missing evidence", "Bổ sung chứng cứ đang chờ"),
          form(
            "workflow-evidence",
            input(
              "source",
              L(
                "Source document or record link",
                "Tài liệu nguồn hoặc đường dẫn hồ sơ",
              ),
              "",
              "text",
              "required minlength=5",
            ) +
              (evidenceStage.key.startsWith("interview_")
                ? select(
                    "candidate_id",
                    L("Received candidate (SHA-256 ID)", "Ứng viên đã tiếp nhận (ID SHA-256)"),
                    (h.stages.find((stage) => stage.key === "cv_intake")?.output?.cvs || []).map(
                      (cv) => [cv.candidate_id, `${cv.filename} · ${cv.candidate_id}`],
                    ),
                  ) +
                  select("result", L("Interview result", "Kết quả phỏng vấn"), [
                    ["pass", L("Pass", "Đạt")],
                    ["fail", L("Fail", "Chưa đạt")],
                  ]) +
                  area(
                    "notes",
                    L(
                      "Interview notes and evidence",
                      "Ghi nhận phỏng vấn và căn cứ",
                    ),
                    "",
                    "required minlength=10",
                  )
                : evidenceStage.key === "offer_acceptance"
                  ? input(
                      "offer_hash",
                      L("Reviewed offer hash", "Hash offer đã duyệt"),
                      h.stages.find((stage) => stage.key === "offer")
                        ?.artifact_hash || "",
                      "text",
                      "required",
                    ) +
                    select(
                      "accepted",
                      L("Candidate acceptance", "Ứng viên chấp nhận"),
                      [
                        ["false", L("Not yet", "Chưa chấp nhận")],
                        ["true", L("Accepted", "Đã chấp nhận")],
                      ],
                    )
                  : evidenceStage.key === "onboarding_setup"
                    ? [
                        "hr_documents",
                        "safety_induction",
                        "role_briefing",
                        "access_verified",
                        "mentor_handover",
                      ]
                        .map((key) =>
                          area(
                            key,
                            {
                              hr_documents: L("HR documents", "Hồ sơ HR"),
                              safety_induction: L(
                                "Safety induction",
                                "Đào tạo an toàn",
                              ),
                              role_briefing: L(
                                "Role briefing",
                                "Bàn giao vai trò",
                              ),
                              access_verified: L(
                                "Verified access",
                                "Quyền truy cập đã kiểm tra",
                              ),
                              mentor_handover: L(
                                "Mentor handover",
                                "Bàn giao người hướng dẫn",
                              ),
                            }[key],
                            "",
                            "required minlength=5",
                          ),
                        )
                        .join("")
                    : deliveryFields),
            L("Record evidence", "Ghi nhận chứng cứ"),
            false,
            L(
              "Include source and the actual records. Interview: transcripts with candidate_id (received CV SHA-256), result and notes. Acceptance: accepted and the approved offer_hash. Onboarding: hr_documents, safety_induction, role_briefing, access_verified, mentor_handover. Delivery: received and invoiced quantity and unit price for each awarded PO line; the three-way match refuses any difference. Recording does not approve the next gate.",
              "Ghi source và hồ sơ thực tế. Phỏng vấn: transcripts gồm candidate_id (SHA-256 của CV đã nhận), result, notes. Nhận offer: accepted và offer_hash đã duyệt. Onboarding: hr_documents, safety_induction, role_briefing, access_verified, mentor_handover. Giao nhận: số lượng nhận và số lượng/đơn giá trên hóa đơn cho từng dòng PO; đối chiếu ba bên từ chối mọi sai khác. Ghi nhận chưa duyệt cổng tiếp theo.",
            ),
          ),
        );
        document.getElementById("managementBody").appendChild(container);
        wireForm(
          "workflow-evidence",
          async (values) => {
            const result = await apiPost("/workflows/" + h.id + "/evidence", {
              stage_key:
                evidenceStage.key === "onboarding_setup"
                  ? "onboarding_evidence"
                  : evidenceStage.key,
              evidence: evidenceStage.key.startsWith("interview_")
                ? {
                    source: values.source,
                    synthetic: h.synthetic === true,
                    transcripts: [
                      {
                        candidate_id: values.candidate_id,
                        result: values.result,
                        notes: values.notes,
                      },
                    ],
                  }
                : evidenceStage.key === "offer_acceptance"
                  ? {
                      source: values.source,
                      synthetic: h.synthetic === true,
                      accepted: values.accepted === "true",
                      offer_hash: values.offer_hash,
                    }
                  : evidenceStage.key === "onboarding_setup"
                    ? { ...values, synthetic: h.synthetic === true }
                    : evidenceStage.key === "delivery"
                      ? {
                          synthetic: h.synthetic === true,
                          source: values.source,
                          grn_lines: poLines.map((_, i) => ({
                            supplier_id: values[`delivery_supplier_${i}`],
                            material_id: values[`delivery_material_${i}`],
                            quantity: Number(values[`grn_qty_${i}`]),
                          })),
                          invoice_lines: poLines.map((_, i) => ({
                            supplier_id: values[`delivery_supplier_${i}`],
                            material_id: values[`delivery_material_${i}`],
                            quantity: Number(values[`invoice_qty_${i}`]),
                            unit_price: Number(values[`invoice_price_${i}`]),
                          })),
                        }
                      : JSON.parse(values.evidence),
            });
            return result;
          },
          guard,
        );
      }
      if ((h.status === "failed" || (h.status === "completed" && h.kind === "procurement")) && ctx.can_administer) {
        const retryButton = document.createElement("button");
        retryButton.className = "btn";
        retryButton.id = "workflow-retry";
        retryButton.title = L("Starts a fresh workflow with new reviews and delivery evidence. Original records remain available.", "Tạo đợt mới, duyệt lại và bổ sung giao nhận mới. Giữ nguyên hồ sơ gốc.");
        retryButton.textContent = L(
          "Retry as a new workflow",
          "Thử lại bằng workflow mới",
        );
        document
          .getElementById("workflow-run")
          .parentNode.appendChild(retryButton);
        retryButton.onclick = async () => {
          retryButton.disabled = true;
          try {
            const next = await apiPost("/workflows/" + h.id + "/retry", {});
            go("#/processes/workflows/" + next.id);
          } catch (err) {
            toast(err.message, true);
            retryButton.disabled = false;
          }
        };
      }
      document.getElementById("workflow-download").onclick = async () => {
        const button = document.getElementById("workflow-download");
        button.disabled = true;
        try {
          const response = await fetch(API + "/workflows/" + encodeURIComponent(h.id) + "/artifacts/download", {headers: authHeaders()});
          if (!response.ok) throw new Error(L("Artifact download failed. Refresh and try again.", "Không tải được hồ sơ. Hãy cập nhật và thử lại."));
          const url = URL.createObjectURL(await response.blob());
          const anchor = document.createElement("a");
          anchor.href = url;
          anchor.download = "workflow-artifacts.md";
          anchor.click();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (err) { toast(err.message, true); }
        finally { if (guard.current()) button.disabled = false; }
      };
      document.getElementById("workflow-refresh").onclick = () =>
        refresh().catch((err) => toast(err.message, true));
      document.getElementById("workflow-run").onclick = async () => {
        document.getElementById("workflow-run").disabled = true;
        try {
          await apiPost("/workflows/" + h.id + "/run", {});
          await refresh();
        } catch (err) {
          toast(err.message, true);
        }
      };
      wireFeedback(h, ctx, guard);
      if (h.correction) {
        const correctionLines =
          h.stages.find((s) => s.key === "po")?.output?.lines || [];
        wireForm(
          "workflow-correction",
          async (values) => {
            const result = await apiPost(
              "/workflows/" + h.id + "/corrections",
              {
                stage_key: h.correction.stage_key,
                expected_version: h.correction.version,
                evidence: {
                  source: "console:corrected-delivery",
                  synthetic: h.synthetic === true,
                  grn_lines: correctionLines.map((_, i) => ({
                    supplier_id: values[`delivery_supplier_${i}`],
                    material_id: values[`delivery_material_${i}`],
                    quantity: Number(values[`grn_qty_${i}`]),
                  })),
                  invoice_lines: correctionLines.map((_, i) => ({
                    supplier_id: values[`delivery_supplier_${i}`],
                    material_id: values[`delivery_material_${i}`],
                    quantity: Number(values[`invoice_qty_${i}`]),
                    unit_price: Number(values[`invoice_price_${i}`]),
                  })),
                },
                reason: values.reason,
              },
            );
            if (guard.current()) await refresh({ force: true });
            return result;
          },
          guard,
        );
      }
      if (h.requested_input)
        wireForm(
          "workflow-supplement",
          async (values) => {
            const result = await apiPost(
              "/workflows/" + h.id + "/supplements",
              {
                stage_key: h.requested_input.stage_key,
                expected_version: h.requested_input.version,
                answer: values.answer,
                reason: values.reason || "",
              },
            );
            if (guard.current()) await refresh({ force: true });
            return result;
          },
          guard,
        );
      // A refreshed stage or feedback revision must not inherit another form's
      // draft. The reviewed offer hash is part of the scope as well.
      const draftScopes = {
        "workflow-evidence": evidenceStage
          ? evidenceStage.id +
            ":" +
            (h.stages.find((stage) => stage.key === "offer")?.artifact_hash ||
              "")
          : null,
        "workflow-feedback-answer": String(h.control?.feedback?.revision),
        "workflow-feedback-confirm": String(h.control?.feedback?.revision),
        "workflow-correction": h.correction
          ? "correction:" + h.correction.version
          : null,
        "workflow-supplement": h.requested_input
          ? "supplement:" + h.requested_input.version
          : null,
      };
      for (const [id, scope] of Object.entries(draftScopes)) {
        const form = document.getElementById(id);
        if (!form) continue;
        form.dataset.draftScope = scope;
        const draft = formDrafts.get(id);
        if (draft?.scope !== scope) continue;
        for (const field of form.querySelectorAll("input,select,textarea")) {
          if (Object.hasOwn(draft.values, field.name))
            field.value = draft.values[field.name];
        }
      }
      if (h.kind === "procurement" && ctx.can_administer) {
        ProcurementIntake.wire(ctx, guard, {
          revision: true,
          initial: procurementRevisionDraft || {brief: h.brief, expected_hash: h.brief_hash},
          submit: (draft) => apiPost("/workflows/" + h.id + "/revisions", draft),
          renderResult: (result) => link("#/approval/" + result.approval_id,
            L("Review this revision before creating a fresh workflow", "Duyệt revision này trước khi tạo workflow mới")),
        });
      }
      wireRubricEditor("workflow-revision");
      wireForm(
        "workflow-revision",
        (values) =>
          apiPost("/workflows/" + h.id + "/revisions", {
            brief: {
              position: values.position,
              boss_brief: values.boss_brief,
              salary_min: Number(values.salary_min),
              salary_max: Number(values.salary_max),
              start_date: values.start_date,
              ...rubricValues(values),
            },
            expected_hash: values.expected_hash,
            reason: values.reason,
          }),
        guard,
        (result) =>
          table(
            [L("Field", "Trường"), L("Before", "Trước"), L("After", "Sau")],
            result.snapshot.diff.map((d) => [
              esc(d.field),
              esc(d.before),
              esc(d.after),
            ]),
          ) +
          link(
            "#/approval/" + result.approval_id,
            L(
              "Review and approve this exact revision",
              "Xem và duyệt đúng revision này",
            ),
          ),
      );

      const feedbackInput = document
        .getElementById("workflow-feedback")
        ?.querySelector("textarea");
      if (feedbackInput) feedbackInput.value = feedbackDraft;
      document.querySelectorAll("[data-campaign-anchor]").forEach(
        (anchor) =>
          (anchor.onclick = (event) => {
            event.preventDefault();
            const target = anchor.dataset.campaignAnchor;
            document
              .getElementById(
                target === "decisions"
                  ? "campaign-decisions"
                  : "campaign-stage-" +
                      (target === "stages" ? active?.key || "brief" : target),
              )
              ?.scrollIntoView({ behavior: "auto", block: "start" });
          }),
      );
      if (active?.status === "waiting_for_approval") {
        const approvals = await apiGet(
          `/tasks/${encodeURIComponent(active.id)}/approvals`,
        );
        if (guard.current() && approvals.items?.length)
          document
            .getElementById("campaign-decisions")
            .insertAdjacentHTML(
              "beforeend",
              link(
                "#/approval/" + approvals.items[0].id,
                L("Review this decision", "Duyệt quyết định này"),
              ),
            );
      }
      if (
        ["running", "assigned"].includes(h.status) ||
        ["pending", "running", "suspended"].includes(h.control?.state) ||
        ["requested", "thinking"].includes(h.control?.feedback?.state)
      )
        refreshTimer = setTimeout(() => {
          if (guard.current())
            refresh().catch((err) => toast(err.message, true));
        }, 10000);
    }
    await refresh();
  }
  function revisionPanel(h, ctx, draft) {
    if (!h.brief || !ctx.can_administer) return "";
    if (h.kind === "procurement" &&
        (!Array.isArray(h.brief.boq) || !Array.isArray(h.brief.suppliers)))
      return card(L("Procurement revision", "Revision procurement"),
        `<p>${esc(L("Source intake is unavailable in this report. Reload with an administrator account to prepare a revision; the current workflow remains available.", "Báo cáo chưa có hồ sơ nguồn để chỉnh sửa. Tải lại bằng tài khoản quản trị để tạo revision; workflow hiện tại vẫn sử dụng được."))}</p>`);
    if (h.kind === "procurement") return ProcurementIntake.panel(ctx, {
      revision: true, expectedHash: h.brief_hash,
    }) + `<p class="form-notice">${esc(L("A different human reviews the exact changes. All stages and approvals restart in a fresh workflow; the original workflow and artifacts stay unchanged. Delivery evidence must be supplied again.", "Người khác duyệt đúng thay đổi. Workflow mới chạy lại các bước và cổng duyệt; workflow và tài liệu cũ giữ nguyên. Cần bổ sung lại chứng từ giao nhận."))}</p>`;
    if (h.kind !== "mep_hiring") return "";
    const v = { ...h.brief, ...draft };
    return card(
      L("Revise the hiring brief", "Điều chỉnh brief tuyển dụng"),
      `<details><summary>${esc(L("Create a revision for review", "Tạo revision để duyệt"))}</summary>` +
        form(
          "workflow-revision",
          `<input type="hidden" name="expected_hash" value="${esc(v.expected_hash || h.brief_hash)}">` +
            input(
              "position",
              L("Position", "Vị trí"),
              v.position,
              "text",
              "required minlength=3 maxlength=200",
            ) +
            area(
              "boss_brief",
              L("Boss brief", "Yêu cầu của Boss"),
              v.boss_brief,
              "required minlength=20 maxlength=10000",
            ) +
            input(
              "salary_min",
              L("Minimum salary (VND)", "Lương tối thiểu (VND)"),
              v.salary_min,
              "number",
              "required min=1 step=1",
            ) +
            input(
              "salary_max",
              L("Maximum salary (VND)", "Lương tối đa (VND)"),
              v.salary_max,
              "number",
              "required min=1 step=1",
            ) +
            input(
              "start_date",
              L("Start date", "Ngày bắt đầu"),
              v.start_date,
              "date",
              "required",
            ) +
            rubricFields(v) +
            area(
              "reason",
              L("Reason and new sources needed", "Lý do và nguồn cần bổ sung"),
              v.reason || "",
              "required minlength=10 maxlength=10000",
            ),
          L("Compare and request review", "So sánh và gửi duyệt"),
          false,
          L(
            "A different privileged human reviews the exact diff. Approval creates a fresh campaign with the same mode and gates. New interviews, acceptance and onboarding records are required. The current campaign remains unchanged and can be paused separately.",
            "Một người có quyền khác người đề xuất sẽ duyệt đúng diff. Duyệt tạo campaign mới cùng chế độ và cổng duyệt. Cần hồ sơ phỏng vấn, acceptance và onboarding mới. Campaign hiện tại giữ nguyên; có thể tạm dừng riêng.",
          ),
        ) +
        `</details>`,
    );
  }
  function waitingPanel(h) {
    if (!h.waiting) return "";
    return card(
      L("Recruitment needs a decision", "Đợt tuyển cần người phụ trách xử lý"),
      `<div role="status"><p>${esc(h.waiting.message)}</p>${fields([
        [L("Approved threshold", "Ngưỡng đã duyệt"), h.waiting.threshold],
        [
          L("Highest recorded score", "Điểm cao nhất đã ghi"),
          h.waiting.highest_score ?? "—",
        ],
        [L("Assessed CVs", "CV đã đánh giá"), h.waiting.candidate_count],
      ])}<p>${esc(L("Use feedback below to plan a new revision with new source evidence, or cancel from the task tree. Resuming this campaign cannot change completed scores, interviews or approvals.", "Dùng feedback bên dưới để lên kế hoạch revision mới với nguồn bổ sung, hoặc hủy từ cây task. Tiếp tục đợt này không thay điểm, phỏng vấn hay quyết định đã ghi."))}</p></div>`,
    );
  }
  function feedbackPanel(h, ctx) {
    if (
      !["completed", "failed", "canceled", "expired"].includes(h.status) &&
      (!h.control?.paused || h.control?.feedback?.state === "failed")
    )
      return card(
        L("Adjust the work", "Điều chỉnh công việc"),
        `<div class="feedback-discussion">${form("workflow-feedback", area("message", L("Feedback or a change in direction", "Feedback hoặc thay đổi yêu cầu"), "", "required minlength=10 maxlength=10000"), L("Pause and ask the agent to reconsider", "Tạm dừng và yêu cầu agent xem lại"), !ctx.can_administer, L("Pauses at a safe boundary. Completed evidence and reviews remain recorded.", "Dừng tại ranh giới an toàn. Chứng cứ và quyết định đã hoàn thành vẫn được giữ."))}</div>`,
      );
    const feedback = h.control?.feedback;
    if (!feedback?.state) return "";
    const assessment = feedback.assessment;
    return card(
      L("Feedback discussion", "Trao đổi feedback"),
      `<p>${esc(feedback.message)}</p>${badge(feedback.state)}${feedback.destination_root_id && feedback.destination_root_id !== h.id ? link("#/processes/workflows/" + feedback.destination_root_id, L("Open the new campaign revision", "Mở revision mới của đợt tuyển")) : ""}${feedback.error ? `<p class="error">${esc(feedback.error)}</p>` : ""}` +
        (assessment
          ? `<p>${esc(assessment.understanding)}</p>${assessment.questions?.length ? `<ul>${assessment.questions.map((q) => `<li>${esc(q)}</li>`).join("")}</ul>` : ""}${table(
              [
                L("Action", "Công việc"),
                L("Owner", "Phụ trách"),
                L("Acceptance", "Điều kiện hoàn thành"),
              ],
              assessment.plan.map((step) => [
                esc(step.action),
                esc(step.owner),
                esc(step.acceptance),
              ]),
            )}<p><b>${esc(L("Proposed skill lesson", "Bài học skill đề xuất"))}:</b> ${esc(assessment.skill_lesson)}</p>`
          : `<p>${esc(L("The agent is reviewing the feedback. This page will refresh.", "Agent đang xem lại feedback. Trang sẽ tự cập nhật."))}</p>`) +
        (feedback.state === "awaiting_confirmation"
          ? form(
              assessment?.questions?.length
                ? "workflow-feedback-answer"
                : "workflow-feedback-confirm",
              area(
                "answers",
                L(
                  "Answers and corrections to the plan",
                  "Trả lời câu hỏi và bổ sung kế hoạch",
                ),
                "",
                assessment?.questions?.length ? "required minlength=5" : "",
              ) +
                select(
                  "new_revision",
                  L("Apply to", "Áp dụng cho"),
                  [
                    [
                      "false",
                      L(
                        "Remaining work in this campaign",
                        "Phần việc còn lại của đợt này",
                      ),
                    ],
                    [
                      "true",
                      L(
                        "A new revision; review completed work again",
                        "Revision mới; duyệt lại phần đã hoàn thành",
                      ),
                    ],
                  ],
                  "false",
                ),
              assessment?.questions?.length
                ? L(
                    "Send answers for model review",
                    "Gửi câu trả lời để model xem lại",
                  )
                : L(
                    "Confirm plan and continue",
                    "Xác nhận kế hoạch và tiếp tục",
                  ),
              !ctx.can_administer,
              L(
                "New corrections go back to the model. Leave the box empty to confirm the reviewed plan. A new revision requests fresh reviews.",
                "Nhập bổ sung sẽ gửi model xem lại. Để trống để xác nhận kế hoạch đã xem. Revision mới yêu cầu các quyết định duyệt mới.",
              ),
            )
          : ""),
    );
  }
  function receiptPanel(h, ctx) {
    if (!h.connector_actions?.length) return "";
    return card(
      L("External-action receipts", "Receipt hành động bên ngoài"),
      h.connector_actions
        .map(
          (action) =>
            `<div><p>${badge(action.state)} ${esc(action.id)}</p>${details(L("Prepared input and observed receipt", "Đầu vào đã lưu và receipt quan sát"), { input: action.snapshot, receipt: action.receipt, error: action.last_error })}${["unknown", "sending", "prepared"].includes(action.state) ? `<button class="btn" data-reconcile="${esc(action.id)}" ${ctx.can_approve ? "" : "disabled"}>${esc(L("Read back mailbox to reconcile", "Đọc lại hộp thư để đối chiếu"))}</button>` : ""}</div>`,
        )
        .join(""),
    );
  }
  function correctionPanel(h, ctx) {
    const correction = h.correction;
    if (!correction) return "";
    const match = correction.match || {};
    const discrepancies = match.discrepancies || [];
    const poLines = h.stages.find((s) => s.key === "po")?.output?.lines || [];
    const delivery = h.stages.find((s) => s.key === "delivery")?.output || {};
    const grnBy = new Map((delivery.grn || []).map((r) => [r.material_id, r]));
    const invoiceBy = new Map(
      (delivery.invoice || []).map((r) => [r.material_id, r]),
    );
    const currentLines = poLines.length
      ? table(
          [
            L("Material", "Vật tư"),
            L("Supplier", "Nhà cung cấp"),
            L("PO", "PO"),
            L("GRN", "GRN"),
            L("Invoice", "Hóa đơn"),
          ],
          poLines.map((line) => {
            const grn = grnBy.get(line.material_id);
            const invoice = invoiceBy.get(line.material_id);
            return [
              esc(line.material_id),
              esc(line.supplier_id),
              esc(`${line.quantity} @ ${line.unit_price}`),
              esc(grn ? grn.quantity : "—"),
              esc(invoice ? `${invoice.quantity} @ ${invoice.unit_price}` : "—"),
            ];
          }),
        )
      : "";
    const discrepancyRows = discrepancies.length
      ? table(
          [
            L("Material", "Vật tư"),
            L("Field", "Trường"),
            L("Document", "Chứng từ"),
            L("Expected", "Mong đợi"),
            L("Actual", "Thực tế"),
            L("GRN", "GRN"),
            L("Message", "Thông báo"),
          ],
          discrepancies.map((d) => [
            esc(d.material_id),
            esc(d.field),
            esc(d.document),
            esc(d.expected),
            esc(d.actual),
            esc(d.grn ?? "—"),
            esc(d.message ?? ""),
          ]),
        )
      : "";
    const deliveryFields = poLines.length
      ? poLines
          .map((line, i) => {
            const grn = grnBy.get(line.material_id);
            const invoice = invoiceBy.get(line.material_id);
            return (
              `<div class="intake-line"><h4>${esc(line.material_id)} · ${esc(line.supplier_id)} — PO ${esc(line.quantity)} @ ${esc(line.unit_price)} VND</h4>` +
              `<input type="hidden" name="delivery_supplier_${i}" value="${esc(line.supplier_id)}">` +
              `<input type="hidden" name="delivery_material_${i}" value="${esc(line.material_id)}">` +
              input(
                `grn_qty_${i}`,
                L("Received quantity (GRN)", "Số lượng nhận (GRN)"),
                grn ? grn.quantity : "",
                "number",
                "required min=0 step=0.001",
              ) +
              input(
                `invoice_qty_${i}`,
                L("Invoiced quantity", "Số lượng trên hóa đơn"),
                invoice ? invoice.quantity : "",
                "number",
                "required min=0 step=0.001",
              ) +
              input(
                `invoice_price_${i}`,
                L("Invoiced unit price (VND)", "Đơn giá hóa đơn (VND)"),
                invoice ? invoice.unit_price : "",
                "number",
                "required min=0 step=1",
              ) +
              `</div>`
            );
          })
          .join("")
      : `<p class="form-notice">${esc(L("The awarded PO lines are missing; refresh the workflow.", "Thiếu dòng PO đã trúng thầu; hãy làm mới workflow."))}</p>`;
    return card(
      L("Three-way-match discrepancy", "Sai khác đối chiếu ba bên"),
      `<p class="form-notice" role="status">${esc(L("The workflow cannot close until PO, GRN and invoice match. No payment has been executed.", "Workflow chưa thể đóng khi PO, GRN và hóa đơn còn sai khác. Chưa thực hiện thanh toán."))}</p>` +
        `<p>${badge(match.conclusion || "not_matched")} ${esc(match.reason || "")}</p>` +
        (currentLines
          ? `<h4>${esc(L("Current values", "Giá trị hiện tại"))}</h4>${currentLines}`
          : "") +
        (discrepancyRows
          ? `<h4>${esc(L("Discrepancies", "Các sai khác"))}</h4>${discrepancyRows}`
          : "") +
        form(
          "workflow-correction",
          deliveryFields +
            area(
              "reason",
              L("Correction reason (min 5)", "Lý do điều chỉnh (tối thiểu 5)"),
              "",
              "required minlength=5 maxlength=10000",
            ),
          L(
            "Record corrected delivery evidence",
            "Ghi nhận chứng cứ giao nhận đã sửa",
          ),
          !ctx.can_approve,
          L(
            "Corrected GRN and invoice quantities and prices are compared again against the approved PO. The prior evidence and this reason are kept, and the workflow resumes in place.",
            "Số lượng và đơn giá GRN/hóa đơn đã sửa được so lại với PO đã duyệt. Chứng cứ cũ và lý do được giữ; workflow tiếp tục tại chỗ.",
          ),
        ),
    );
  }
  function supplementPanel(h, ctx) {
    const request = h.requested_input;
    if (!request) return "";
    const missing = request.missing || [];
    return card(
      L("The model needs a business answer", "Model cần câu trả lời nghiệp vụ"),
      `<div role="status"><p>${esc(request.question)}</p>` +
        (missing.length
          ? `<p><b>${esc(L("Missing", "Còn thiếu"))}:</b></p><ul>${missing
              .map((item) => `<li>${esc(item)}</li>`)
              .join("")}</ul>`
          : "") +
        (request.reason ? `<p>${esc(request.reason)}</p>` : "") +
        `</div>` +
        form(
          "workflow-supplement",
          area(
            "answer",
            L("Answer", "Câu trả lời"),
            "",
            "required minlength=1 maxlength=10000",
          ) +
            area(
              "reason",
              L(
                "Reason and sources (optional)",
                "Lý do và nguồn (không bắt buộc)",
              ),
              "",
              "maxlength=10000",
            ),
          L("Send the business answer", "Gửi câu trả lời nghiệp vụ"),
          !ctx.can_approve,
          L(
            "The answer is recorded with your identity and resumes the same workflow. It does not approve the next gate.",
            "Câu trả lời được ghi cùng danh tính của bạn và tiếp tục đúng workflow này. Nó không duyệt cổng tiếp theo.",
          ),
        ),
    );
  }
  function wireFeedback(h, ctx, guard) {
    if (document.getElementById("workflow-feedback"))
      wireForm(
        "workflow-feedback",
        (values) => apiPost("/workflows/" + h.id + "/feedback", values),
        guard,
      );
    if (document.getElementById("workflow-feedback-answer"))
      wireForm(
        "workflow-feedback-answer",
        (values) =>
          apiPost("/workflows/" + h.id + "/feedback/answer", {
            revision: h.control.feedback.revision,
            answers: values.answers,
          }),
        guard,
      );
    if (document.getElementById("workflow-feedback-confirm"))
      wireForm(
        "workflow-feedback-confirm",
        async (values) => {
          if (values.answers?.trim())
            return apiPost("/workflows/" + h.id + "/feedback/answer", {
              revision: h.control.feedback.revision,
              answers: values.answers,
            });
          const result = await apiPost(
            "/workflows/" + h.id + "/feedback/confirm",
            {
              revision: h.control.feedback.revision,
              answers: values.answers,
              new_revision: values.new_revision === "true",
            },
          );
          if (guard.current()) go("#/processes/workflows/" + result.id);
        },
        guard,
      );
    document.querySelectorAll("[data-reconcile]").forEach(
      (button) =>
        (button.onclick = async () => {
          button.disabled = true;
          try {
            const result = await apiPost(
              "/workflows/" +
                h.id +
                "/actions/" +
                button.dataset.reconcile +
                "/reconcile",
              {},
            );
            toast(
              result.state === "confirmed" || result.not_attempted
                ? L(
                    "Evidence reconciled. Resume the workflow when ready.",
                    "Đã đối chiếu. Tiếp tục workflow khi sẵn sàng.",
                  )
                : L(
                    "Still uncertain; no message was resent.",
                    "Kết quả chưa rõ; chưa gửi lại mail.",
                  ),
            );
            if (guard.current()) route();
          } catch (error) {
            toast(error.message, true);
            button.disabled = false;
          }
        }),
    );
  }
  return { render };
})();
