/* Source intake creates a campaign; approvals and external writes remain server-owned. */
const ProcurementIntake = (() => {
  const { L, card, form, input, area, select, wireForm } = Management;
  function panel(ctx, options = {}) {
    const revision = options.revision === true;
    return card(
      revision ? L("Revise procurement sources", "Điều chỉnh nguồn procurement") : L("Prepare a real purchase", "Chuẩn bị đợt mua sắm thật"),
      `<details><summary>${esc(L("Add BOQ and supplier quotations", "Nhập BOQ và báo giá nhà cung cấp"))}</summary><p>${esc(L("The demo fills fictional source records for editing. Create and run remain separate actions; both human review gates remain mandatory. No RFQ, PO or payment is sent.", "Dữ liệu demo là hồ sơ nguồn hư cấu để chỉnh sửa. Tạo và chạy là các thao tác riêng; vẫn phải qua hai cổng duyệt của người. Không gửi RFQ, phát hành PO hay thanh toán."))}</p><button type="button" class="btn" id="intake-fill-demo" ${ctx.can_administer ? "" : "disabled"}>${esc(L("Fill demo sources", "Điền dữ liệu demo"))}</button>` +
        form(
          "procurement-intake",
          area(
            "boss_brief",
            L(
              "Purchase brief and acceptance criteria",
              "Yêu cầu mua sắm và điều kiện chấp nhận",
            ),
            "",
            "required minlength=20",
          ) +
            input(
              "boq_source",
              L("BOQ source document", "Tài liệu BOQ nguồn"),
              "",
              "text",
              "required",
            ) +
            input(
              "material_review_owner",
              L(
                "Material quality review owner",
                "Người phụ trách duyệt chất lượng vật tư",
              ),
              "",
              "text",
              "required",
            ) +
            input(
              "need_date",
              L("Required delivery date", "Ngày cần vật tư"),
              "",
              "date",
              "required",
            ) +
            input(
              "g3_date",
              L("G3 milestone", "Mốc G3"),
              "",
              "date",
              "required",
            ) +
            select(
              "synthetic",
              L("Input provenance", "Nguồn dữ liệu"),
              [
                ["false", L("Real purchase sources", "Nguồn mua sắm thật")],
                [
                  "true",
                  L(
                    "Fictional acceptance sources — real review gates",
                    "Nguồn nghiệm thu hư cấu — vẫn phải duyệt thật",
                  ),
                ],
              ],
              "false",
            ) +
            `<fieldset class="wide intake-group"><legend>1 · ${esc(L("BOQ materials", "Danh mục vật tư BOQ"))}</legend><div id="intake-materials"></div><button class="btn sm" type="button" id="intake-add-material">${esc(L("Add material", "Thêm vật tư"))}</button></fieldset>` +
            `<fieldset class="wide intake-group"><legend>2 · ${esc(L("Supplier source records", "Hồ sơ nguồn nhà cung cấp"))}</legend><p class="form-notice">${esc(L("At least three suppliers. Record actual legal, financial, HSE and quotation sources.", "Tối thiểu ba NCC. Ghi nguồn pháp lý, tài chính, HSE và báo giá thực tế."))}</p><div id="intake-suppliers"></div><button class="btn sm" type="button" id="intake-add-supplier">${esc(L("Add supplier", "Thêm nhà cung cấp"))}</button></fieldset>` +
            (revision ? area("revision_reason", L("Reason and new sources", "Lý do và nguồn mới"), "", "required minlength=10 maxlength=10000") + `<input type="hidden" name="expected_hash" value="${esc(options.expectedHash || "")}">` : "") +
            `<fieldset class="wide intake-group"><legend>3 · ${esc(L("Quote each BOQ line", "Báo giá từng dòng BOQ"))}</legend><p class="form-notice">${esc(L("Quantities follow the BOQ. Certificates and conformity are source claims for QA to verify; a human material review remains mandatory.", "Số lượng lấy từ BOQ. Chứng chỉ và tính phù hợp là khai báo nguồn để QA kiểm tra; vẫn phải qua người vật tư duyệt."))}</p><div id="intake-quotes"></div></fieldset>`,
          revision ? L("Compare and request review", "So sánh và gửi duyệt") : L("Create procurement for review", "Tạo đợt mua sắm để xét duyệt"),
          !ctx.can_administer,
          L(
            "Creation does not run work, send RFQs, issue POs or pay. Delivery and invoices are supplied later with their own evidence.",
            "Tạo xong chưa chạy, chưa gửi RFQ, phát hành PO hay thanh toán. Hồ sơ giao nhận và hóa đơn được bổ sung ở bước riêng.",
          ),
        ) +
        `</details>`,
    );
  }
  function wire(ctx, guard, options = {}) {
    const host = document.getElementById("procurement-intake");
    if (!host) return;
    let materialSequence = 0,
      supplierSequence = 0,
      rowSequence = 0;
    const quoteHost = () => document.getElementById("intake-quotes");
    const rowValues = (node) =>
      Object.fromEntries(
        Array.from(node.querySelectorAll("input,select,textarea")).map((el) => [
          el.name,
          el.value,
        ]),
      );
    const materialRows = () =>
      Array.from(host.querySelectorAll("[data-intake-material]"));
    const supplierRows = () =>
      Array.from(host.querySelectorAll("[data-intake-supplier]"));
    const materials = () => materialRows().map(rowValues);
    // A quotation belongs to a supplier *row* and a material *row*, keyed by
    // their stable data-row-id, never by the user-editable business IDs. Editing
    // a business ID therefore keeps that row's quotation, and removing a row
    // drops its quotation for good so a later row cannot inherit it.
    const pairKey = (sRow, mRow) => sRow.dataset.rowId + "|" + mRow.dataset.rowId;
    const quoteNodes = new Map();
    function quoteLine(key) {
      const line = document.createElement("div");
      line.className = "intake-line";
      line.dataset.intakeQuote = key;
      line.innerHTML =
        `<h4></h4><div class="manage-form">` +
        input(
          "unit_price",
          L("Unit price (VND)", "Đơn giá (VND)"),
          "",
          "number",
          "required min=1 step=1",
        ) +
        input(
          "delivery_days",
          L("Delivery (days)", "Giao trong (ngày)"),
          "",
          "number",
          "required min=0 max=3650 step=1",
        ) +
        input(
          "warranty_months",
          L("Warranty (months)", "Bảo hành (tháng)"),
          "",
          "number",
          "required min=0 max=1200 step=1",
        ) +
        input(
          "certificate_ref",
          L(
            "Certificate source (blank if missing)",
            "Nguồn chứng chỉ (để trống nếu thiếu)",
          ),
        ) +
        select(
          "spec_compliant",
          L(
            "Technical source confirms compliance",
            "Nguồn kỹ thuật xác nhận phù hợp",
          ),
          [
            ["false", L("Unverified / no", "Chưa xác minh / không")],
            ["true", L("Yes, subject to QA review", "Có, chờ QA kiểm tra")],
          ],
          "false",
        ) +
        `</div>`;
      quoteNodes.set(key, line);
      return line;
    }
    // Field edits only refresh the visible labels. They never replace an input
    // node, so a blur cannot discard a quotation being typed.
    function syncQuoteLabels() {
      for (const [key, line] of quoteNodes) {
        const [sId, mId] = key.split("|");
        const sRow = host.querySelector('[data-row-id="' + sId + '"]');
        const mRow = host.querySelector('[data-row-id="' + mId + '"]');
        if (!sRow || !mRow) continue;
        const group = line.closest("[data-quote-group]");
        if (group) {
          group.querySelector("h3").textContent = rowValues(sRow).supplier_id;
        }
        const m = rowValues(mRow);
        line.querySelector("h4").textContent =
          m.material_id + " · " + m.name + " — " + m.quantity + " " + m.unit;
      }
    }
    // Reconcile the quotation panel with the current rows. Existing lines are
    // kept in place (values, validation state and focus survive); only lines for
    // new or removed rows are added or dropped. Structural work happens on row
    // add/remove only.
    function ensureQuotes() {
      const panel = quoteHost();
      const materialIds = new Set(materialRows().map((r) => r.dataset.rowId));
      const supplierIds = new Set(supplierRows().map((r) => r.dataset.rowId));
      for (const [key, line] of Array.from(quoteNodes)) {
        const parts = key.split("|");
        if (!supplierIds.has(parts[0]) || !materialIds.has(parts[1])) {
          line.remove();
          quoteNodes.delete(key);
        }
      }
      for (const group of Array.from(panel.querySelectorAll("[data-quote-group]"))) {
        if (!supplierIds.has(group.dataset.quoteGroup)) group.remove();
      }
      for (const sRow of supplierRows()) {
        const sId = sRow.dataset.rowId;
        let group = panel.querySelector('[data-quote-group="' + sId + '"]');
        if (!group) {
          group = document.createElement("div");
          group.dataset.quoteGroup = sId;
          group.innerHTML = "<h3></h3>";
        }
        for (const mRow of materialRows()) {
          const key = pairKey(sRow, mRow);
          let line = quoteNodes.get(key);
          if (!line) line = quoteLine(key);
          group.appendChild(line);
        }
        panel.appendChild(group);
      }
      syncQuoteLabels();
    }
    function addMaterial() {
      const row = document.createElement("div");
      row.className = "intake-line";
      row.dataset.intakeMaterial = "true";
      row.dataset.rowId = "r" + ++rowSequence;
      row.innerHTML =
        `<div class="manage-form">` +
        input(
          "material_id",
          L("Material ID", "Mã vật tư"),
          "MAT-" + ++materialSequence,
          "text",
          "required pattern='[A-Za-z0-9_-]{1,80}'",
        ) +
        input(
          "name",
          L("Material name", "Tên vật tư"),
          "",
          "text",
          "required",
        ) +
        input(
          "quantity",
          L("Quantity", "Số lượng"),
          "",
          "number",
          "required min=0.001 step=0.001",
        ) +
        input("unit", L("Unit", "Đơn vị"), "", "text", "required") +
        area(
          "technical_spec",
          L("Technical specification", "Yêu cầu kỹ thuật"),
          "",
          "required minlength=5",
        ) +
        select("long_lead", L("Long lead", "Thời gian cung ứng dài"), [
          ["false", L("No", "Không")],
          ["true", L("Yes", "Có")],
        ]) +
        `</div><button type="button" class="btn sm" data-remove>${esc(L("Remove material", "Xóa vật tư"))}</button>`;
      document.getElementById("intake-materials").appendChild(row);
      row.querySelector("[data-remove]").onclick = () => {
        row.remove();
        ensureQuotes();
      };
      row.oninput = syncQuoteLabels;
      row.onchange = syncQuoteLabels;
      ensureQuotes();
    }
    function addSupplier() {
      const row = document.createElement("div");
      row.className = "intake-line";
      row.dataset.intakeSupplier = "true";
      row.dataset.rowId = "r" + ++rowSequence;
      row.innerHTML =
        `<div class="manage-form">` +
        input(
          "supplier_id",
          L("Supplier ID", "Mã NCC"),
          "NCC-" + ++supplierSequence,
          "text",
          "required pattern='[A-Za-z0-9_-]{1,80}'",
        ) +
        select(
          "legal_valid",
          L("Legal status verified", "Pháp lý đã xác minh hợp lệ"),
          [
            ["false", L("No / incomplete", "Không / chưa đủ")],
            ["true", L("Yes", "Có")],
          ],
        ) +
        [
          ["legal_ref", L("Legal source", "Nguồn pháp lý")],
          ["financial_ref", L("Financial source", "Nguồn tài chính")],
          ["hse_ref", L("HSE source", "Nguồn HSE")],
          ["quote_ref", L("Quotation source", "Nguồn báo giá")],
          ["financial_health", L("Financial assessment", "Đánh giá tài chính")],
          ["hse", L("HSE assessment", "Đánh giá HSE")],
        ]
          .map(([key, label]) => input(key, label, "", "text", "required"))
          .join("") +
        `</div><button type="button" class="btn sm" data-remove>${esc(L("Remove supplier", "Xóa NCC"))}</button>`;
      document.getElementById("intake-suppliers").appendChild(row);
      row.querySelector("[data-remove]").onclick = () => {
        row.remove();
        ensureQuotes();
      };
      row.oninput = syncQuoteLabels;
      row.onchange = syncQuoteLabels;
      ensureQuotes();
    }
    document.getElementById("intake-add-material").onclick = addMaterial;
    document.getElementById("intake-add-supplier").onclick = addSupplier;
    addMaterial();
    for (let n = 0; n < 3; n++) addSupplier();
    let edited = false;
    host.addEventListener("input", () => { edited = true; });
    host.addEventListener("change", () => { edited = true; });
    host.addEventListener("click", (event) => {
      if (event.target.closest("[data-remove],#intake-add-material,#intake-add-supplier")) edited = true;
    });
    function populate(data) {
      const setValues = (node, values) => {
        for (const [name, value] of Object.entries(values)) {
          const field = node.querySelector(`[name="${name}"]`);
          if (field && !Array.isArray(value)) field.value = String(value);
        }
      };
      for (const row of [...materialRows(), ...supplierRows()]) row.remove();
      ensureQuotes();
      for (const material of data.boq) {
        addMaterial();
        setValues(materialRows().at(-1), material);
      }
      for (const supplier of data.suppliers) {
        addSupplier();
        setValues(supplierRows().at(-1), supplier);
      }
      setValues(host, Object.fromEntries(
        ["boss_brief", "boq_source", "material_review_owner", "need_date", "g3_date", "synthetic"].map(key => [key, data[key]])
      ));
      ensureQuotes();
      supplierRows().forEach((supplierRow, supplierIndex) => {
        materialRows().forEach((materialRow, materialIndex) => {
          setValues(quoteNodes.get(pairKey(supplierRow, materialRow)),
            data.suppliers[supplierIndex].quotes.find(quote => quote.material_id === data.boq[materialIndex].material_id) || {});
        });
      });
      syncQuoteLabels();
    }
    const fillDemo = document.getElementById("intake-fill-demo");
    if (options.revision) fillDemo.hidden = true;
    fillDemo.onclick = async () => {
      fillDemo.disabled = true;
      try {
        const sample = await apiGet("/workflows/examples/intake", { kind: "procurement" });
        if (!guard.current()) return;
        if (edited && !window.confirm(L("Replace the current form with fictional demo sources?", "Thay nội dung đang nhập bằng dữ liệu demo hư cấu?"))) return;
        populate(sample.intake);
        edited = true;
        host.closest("details").open = true;
        toast(L("Fictional sources filled. Review and create when ready.", "Đã điền nguồn hư cấu. Kiểm tra rồi tạo khi sẵn sàng."));
      } catch (error) {
        toast(error.message, true);
      } finally {
        if (guard.current()) fillDemo.disabled = !ctx.can_administer;
      }
    };
    function payload() {
      const value = (name) => host.querySelector(`[name="${name}"]`).value;
      const synthetic = value("synthetic") === "true";
      const boq = materials().map((m) => ({
        ...m,
        quantity: Number(m.quantity),
        long_lead: m.long_lead === "true",
      }));
      const suppliersPayload = supplierRows().map((sRow) => {
        const s = rowValues(sRow);
        return {
          ...s,
          synthetic,
          legal_valid: s.legal_valid === "true",
          quotes: materialRows().map((mRow) => {
            const m = rowValues(mRow);
            const line = quoteNodes.get(pairKey(sRow, mRow));
            const q = line ? rowValues(line) : {};
            return {
              ...q,
              material_id: m.material_id,
              quantity: Number(m.quantity),
              unit_price: Number(q.unit_price),
              delivery_days: Number(q.delivery_days),
              warranty_months: Number(q.warranty_months),
              spec_compliant: q.spec_compliant === "true",
              currency: "VND",
            };
          }),
        };
      });
      return {
        ...Object.fromEntries(
          [
            "boss_brief",
            "boq_source",
            "material_review_owner",
            "need_date",
            "g3_date",
          ].map((k) => [k, value(k)]),
        ),
        synthetic,
        boq,
        suppliers: suppliersPayload,
      };
    }
    host.intakeDraft = () => ({
      brief: payload(),
      reason: host.querySelector('[name="revision_reason"]')?.value || "",
      expected_hash: host.querySelector('[name="expected_hash"]')?.value || "",
    });
    if (options.initial) {
      populate(options.initial.brief || options.initial);
      const reason = host.querySelector('[name="revision_reason"]');
      if (reason) reason.value = options.initial.reason || "";
      const hash = host.querySelector('[name="expected_hash"]');
      if (hash && options.initial.expected_hash) hash.value = options.initial.expected_hash;
    }
    wireForm(
      "procurement-intake",
      async () => {
        if (options.submit) return options.submit(host.intakeDraft());
        const created = await apiPost("/workflows/procurement", payload());
        if (guard.current()) go("#/processes/workflows/" + created.id);
      },
      guard,
      options.renderResult,
    );
  }
  return { panel, wire };
})();
