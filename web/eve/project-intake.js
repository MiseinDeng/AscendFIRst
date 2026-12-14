(() => {
  "use strict";

  const folder = document.querySelector("#project-intake-folder");
  const single = document.querySelector("#project-intake-file");
  const submit = document.querySelector("#project-intake-submit");
  const result = document.querySelector("#project-intake-result");
  const intake = document.querySelector("#project-intake");
  const localPath = document.querySelector("#project-intake-local-path");
  const pickFile = document.querySelector("#project-intake-pick-file");
  const pickFolder = document.querySelector("#project-intake-pick-folder");
  const registered = document.querySelector("#registered-project");
  const research = document.querySelector("#project-intake-research");
  const source = document.querySelector("#project-intake-source");
  const metricField = document.querySelector("#project-intake-metric-field");
  const metric = document.querySelector("#project-intake-metric");
  const draftPanel = document.querySelector("#operator-draft-panel");
  const draftName = document.querySelector("#operator-draft-name");
  const draftFamily = document.querySelector("#operator-draft-family");
  const draftWorkloadField = document.querySelector("#operator-draft-workload-field");
  const draftWorkload = document.querySelector("#operator-draft-workload");
  const draftOperation = document.querySelector("#operator-draft-operation");
  const draftDtypes = draftPanel.querySelectorAll(".operator-draft-dtypes input");
  const draftInvocation = document.querySelector("#operator-draft-invocation");
  const draftChip = document.querySelector("#operator-draft-chip");
  const draftArch = document.querySelector("#operator-draft-arch");
  const draftCann = document.querySelector("#operator-draft-cann");
  const draftCustomFields = document.querySelector("#operator-draft-custom-fields");
  const draftSemantics = document.querySelector("#operator-draft-semantics");
  const draftTensorInputs = document.querySelector("#operator-draft-inputs-json");
  const draftCases = document.querySelector("#operator-draft-cases-json");
  const draftScalars = document.querySelector("#operator-draft-scalars-json");
  const draftRefOrigin = document.querySelector("#operator-draft-ref-origin");
  const draftRefCodeField = document.querySelector("#operator-draft-ref-code-field");
  const draftRefCode = document.querySelector("#operator-draft-ref-code");
  const draftCreate = document.querySelector("#operator-draft-create");
  const draftConfirm = document.querySelector("#operator-draft-confirm");
  const draftSubmit = document.querySelector("#operator-draft-submit");
  const draftPreview = document.querySelector("#operator-draft-preview");
  const draftFeedback = document.querySelector("#operator-draft-status");
  const draftInputSelector = "input, select, textarea";
  const draftInputs = draftPanel.querySelectorAll(draftInputSelector);
  const labels = { build: "构建", correctness: "正确性校验", benchmark: "计时" };
  const draftOperations = {
    elementwise_binary: ["add", "sub", "mul", "silu_add"],
    tailed_reduction: ["row_sum", "row_max", "row_mean"],
    row_softmax: ["softmax", "log_softmax"],
    rms_norm: ["rms_norm"],
    layer_norm: ["layer_norm"],
    matmul: ["matmul", "matmul_bias"],
    custom_op: ["custom"],
  };
  const draftArches = {"910C": "dav-2201", "910B": "dav-c220", "950PR": "dav-3510", "310P": "ascend310p"};
  const draftStates = {reviewable: "待确认", confirmed: "已确认", submitted: "已提交"};
  const projectLimit = 64 * 1024 * 1024;
  const bodyLimit = 96 * 1024 * 1024;
  const fileLimit = 4096;
  const projectLimitMessage = "工程须包含 1 至 4096 个文件，合计不超过 64 MiB。";
  const bodyLimitMessage = "工程导入请求体不能超过 96 MiB。";
  const excluded = new Set([".git", "__pycache__"]);
  const sourceExtension = /\.(asc|c|cc|cpp|cxx|h|hpp)$/i;
  const protectedName = /\b(builds?|cmake|tests?|testing|verify|verification|checks?|correctness|bench|benches|benchmarks?|references?|ref|golden|oracle|timing|timer|metrics|measure|measurement|profiling|harness|driver)\b/;
  let busy = false;
  let picking = false;
  let revision = 0;
  let nativeSelection = null;
  let droppedSelection = null;
  let lastReceipt = null;
  let operatorDraft = null;
  let draftPending = false;
  let previousReferenceOrigin = draftRefOrigin.value;

  function readFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(",") + 1));
      reader.onerror = () => reject(new Error(`无法读取 ${file.name}。请重新选择工程目录。`));
      reader.readAsDataURL(file);
    });
  }

  function selected() {
    const file = droppedSelection?.single ?? single.files[0];
    if (file) {
      if (!/\.(asc|c|cc|cpp|cxx|zip|json)$/i.test(file.name) || !file.size) {
        throw new Error("请选择非空的算子源码、ZIP 题包或算子契约 JSON。");
      }
      if (file.size > projectLimit) throw new Error(projectLimitMessage);
      return {title: file.name, files: [{file, parts: [file.name, file.name]}]};
    }
    const entries = droppedSelection?.entries ?? Array.from(folder.files, file => ({ file, parts: file.webkitRelativePath.split("/") }));
    const title = entries[0]?.parts[0];
    if (!title || entries.some(({ parts }) => parts.length < 2 || parts[0] !== title)) {
      throw new Error("请选择一个完整的工程目录。");
    }
    const files = entries.filter(({ parts }) => !parts.slice(1).some(part => excluded.has(part.toLowerCase())));
    const size = files.reduce((total, { file }) => total + file.size, 0);
    if (!files.length || files.length > fileLimit || size > projectLimit) {
      throw new Error(projectLimitMessage);
    }
    return { title, files };
  }

  function line(tag, value) {
    const element = document.createElement(tag);
    element.textContent = value;
    return element;
  }

  function clearResearch() {
    research.hidden = true;
    source.replaceChildren(new Option("只接入工程", ""));
    metricField.hidden = true;
  }

  async function listResearchFiles(current) {
    const { files } = selected();
    const file = droppedSelection?.single ?? single.files[0];
    if (file) {
      result.textContent = /\.(zip|json)$/i.test(file.name)
        ? "先核对原始题包与验证契约，提交自主研发任务后由模型编写首版。"
        : "接入后将按源码内容查找已登记的工程和参考算子库。";
      return;
    }
    const paths = files.map(({ file, parts }) => ({ file, path: parts.slice(1).join("/") }));
    const stages = paths.find(({ path }) => path === "stages.json")?.file;
    if (stages && stages.size <= 64 * 1024) {
      const definition = await stages.text().then(text => JSON.parse(text)).catch(() => null);
      if (definition && Object.hasOwn(definition, "research")) {
        if (current === revision) result.textContent = "工程已有研究配置，将沿用其中的研究范围。";
        return;
      }
    }
    if (current !== revision || busy) return;
    const names = new Set(paths.map(({ path }) => path));
    const cmakeRoots = paths.map(({path}) => /^([^/]+)\/CMakeLists\.txt$/.exec(path)?.[1]).filter(Boolean);
    if (!stages && names.has("reference.py") && names.has("kernel.py") && cmakeRoots.some(root =>
      paths.some(({path}) => path.startsWith(root + "/") && path.endsWith(".asc")))) {
      result.textContent = "接入后将核对 Ascend C 的运行入口、设备源码和计时指标。";
      return;
    }
    const editable = paths.filter(({ file, path }) => {
      const names = path.replace(/([a-z0-9])([A-Z])/g, "$1 $2").toLowerCase().replace(/[^a-z]+/g, " ");
      return sourceExtension.test(path) && !protectedName.test(names) && file.size <= 2 * 1024 * 1024;
    }).map(({ path }) => path).sort();
    source.append(...editable.map(path => new Option(path, path)));
    research.hidden = !editable.length;
  }

  function useImportedProject(project, objective) {
    const taskMode = project.requires_agent || project.agent_contract ? "agent" : undefined;
    const key = "registered-" + project.id;
    sampleProjects[key] = project;
    if (!Array.from(registered.options).some(option => option.value === key)) {
      registered.add(new Option(project.title, key));
    }
    if (!dialog.open) {
      document.querySelector("#classic-intake-dialog").close();
      void openCreation({project, objective, taskMode});
      return;
    }
    registered.value = key;
    document.querySelector("#registered-project-field").hidden = false;
    fillProjectSample(key, project.title, objective, taskMode);
  }

  function refreshRegisteredProject(project) {
    if (!project.id || !project.trusted_config) return;
    sampleProjects["registered-" + project.id] = project;
    chatSchedule(0);
    void loadSampleProjects();
  }

  function showIntakeActions(project, defaultObjective, output) {
    if (project.status !== "ready_for_preview" || !project.id || !project.trusted_config) return;
    const area = document.createElement("div");
    area.className = "task-actions";
    const feedback = line("p", "");
    feedback.className = "chat-feedback";
    feedback.setAttribute("role", "status");
    if (eveAssistantFirst() && workspaceChat.mainUi.intakeSlot.contains(intake)) {
      const ordinary = chatButton("预览普通任务", () => void choose(false));
      const continuous = chatButton("配置持续研究", () => void choose(true));
      async function choose(advanced) {
        ordinary.disabled = continuous.disabled = true;
        feedback.textContent = advanced ? "正在准备持续研究表单…" : "正在核对普通任务提案…";
        try {
          const options = {project, objective: chatScope("").draft.trim() || defaultObjective};
          if (advanced) await openPilotContinuous(options);
          else await createPilotProjectProposal(options);
          feedback.textContent = "";
        } catch (error) {
          feedback.textContent = error.message;
        } finally {
          ordinary.disabled = continuous.disabled = false;
        }
      }
      area.append(ordinary, continuous);
    } else {
      area.append(chatButton("填入任务表单", () => useImportedProject(project, defaultObjective)));
    }
    output.append(area, feedback);
  }

  function showReceipt(project, output = result) {
    const receiptHeading = document.createElement("p");
    receiptHeading.className = "heading-label";
    if (project.agent_contract) {
      const {source_file, input_sha256} = project.agent_contract;
      output.replaceChildren(
        iconLabel(receiptHeading, "shield", `已核对 ${project.title} 的官方题包和独立验收范围。`),
        line("p", `任务授权后，AscendFIRst 会编写 ${source_file}，验证通过后继续性能研究。`),
        line("p", `原始输入 SHA-256 ${input_sha256}`));
      showIntakeActions(project, "依据官方题包编写 Ascend C 实现，通过独立验证后继续降低耗时。", output);
      return;
    }
    if (project.research_candidates?.length) {
      output.replaceChildren(...project.missing.map(message => line("p", message)));
      for (const candidate of project.research_candidates) {
        const button = line("button", candidate.target + " · " + candidate.source_file);
        button.type = "button";
        button.className = "button secondary small";
        button.addEventListener("click", () => importSelection(undefined, candidate));
        output.append(button);
      }
      return;
    }
    if (project.reuse?.status === "ambiguous") {
      output.replaceChildren(...project.missing.map(message => line("p", message)));
      const metrics = {sum_case_medians_us: "各用例中位耗时之和（微秒）", median_us_per_call: "每次调用中位耗时（微秒）", median_ms: "中位耗时（毫秒）"};
      for (const match of project.reuse.matches ?? []) {
        const button = iconLabel(document.createElement("button"), "project", `${match.title} · ${metrics[match.metric] ?? match.metric} · ${match.config_sha256.slice(0, 8)}`);
        button.type = "button";
        button.className = "button secondary small";
        button.addEventListener("click", () => importSelection({id: match.id, source_file: match.source_file,
          source_sha256: match.source_sha256, config_sha256: match.config_sha256}));
        output.append(button);
      }
      for (const match of project.reuse.upstream_matches ?? []) output.append(line("p", match.project_path));
      return;
    }
    output.replaceChildren(iconLabel(receiptHeading, "project", `${project.status === "ready_for_preview" ? "已接入" : "已读取"} ${project.title} · ${project.files} 个文件`));
    if (project.invocation_kind === "aclnn_registry") {
      output.append(line("p", "ACLNN 注册算子（隔离前缀安装与四域计时）"));
    }
    const entries = document.createElement("ul");
    for (const [stage, entry] of Object.entries(project.entrypoints)) {
      entries.append(line("li", `${labels[stage]} · ${entry.path ?? entry.argv.map(arg => JSON.stringify(arg)).join(" ")}`));
    }
    for (const missing of project.missing) entries.append(line("li", missing));
    for (const item of project.runtime_requirements ?? []) entries.append(line("li", item));
    output.append(entries, line("p", `源码 SHA-256 ${project.source_sha256}`));
    if (project.upstream) {
      const origin = project.upstream;
      output.append(line("p", `原始参考工程 · ${origin.project_path} · 提交 ${origin.commit}`));
    }
    if (project.foundation_review) output.append(renderFoundationReview(project.foundation_review));
    if (project.config_sha256) output.append(line("p", `配置 SHA-256 ${project.config_sha256}`));
    if (project.bootstrap) {
      output.append(line("p", `已冻结 ${project.bootstrap.source_file}。历史作者回执已归档。`));
    }
    if (project.status !== "ready_for_preview") return;
    if (project.research) {
      output.append(line("p", `自主研究范围 · ${project.research.source_file} · ${project.research.metric}`));
    }
    if (project.requires_agent) {
      showIntakeActions(project, "按已确认的算子定义编写 Ascend C 实现，用独立参考核对正确性并记录耗时。", output);
      return;
    }
    if (project.invocation_kind === "aclnn_registry" || ["native-ascendc", "registered-source-reuse", "generated-operator"].includes(project.adapter)) {
      if (project.reuse) {
        const recovered = {bundled_reference: "从内置参考库恢复", upstream: "从已配置的参考库恢复"}[project.reuse.status] ?? "沿用已登记的";
        output.append(line("p", `${recovered}工程调用、独立参考及输入，共 ${project.files} 个文件`),
          line("p", `本次上传源码 SHA-256 ${project.reuse.uploaded_sha256}`));
      }
      if (!project.research) output.append(line("p", "可运行基线。配置自主研究范围需要明确指定可改的设备源码。"));
      const objective = project.research
        ? "使用原工程的输入和参考实现，验证 Ascend C 基线并研究可加速的设备源码。"
        : "使用原工程的输入和参考实现，验证 Ascend C 基线并记录耗时。";
      showIntakeActions(project, objective, output);
      return;
    }
    if (Object.values(project.entrypoints).some(entry => entry.path)) {
      output.append(line("p", "校验使用工程自己的脚本。计时脚本须写入 AF_RESULT_PATH，或在最后一行输出含数值指标的 JSON。"));
    }
    showIntakeActions(project, "核对本工程的构建、校验和计时结果，形成基线证据。", output);
  }

  function readDraftObjects(input, label, allowEmpty = false) {
    let entries;
    try {
      entries = JSON.parse(input.value);
    } catch {
      throw new Error(`${label}须为有效的 JSON 数组。`);
    }
    if (!Array.isArray(entries) || (!allowEmpty && !entries.length)
        || entries.some(entry => !entry || typeof entry !== "object" || Array.isArray(entry))) {
      throw new Error(`${label}须为${allowEmpty ? "" : "非空的"} JSON 对象数组。`);
    }
    return entries;
  }

  function readDraftDefinition() {
    const name = draftName.value.trim();
    const dtypes = [...draftDtypes].filter(input => input.checked).map(input => input.value);
    const arch = draftArch.value.trim();
    const cann = draftCann.value.trim();
    const custom = draftFamily.value === "custom_op";
    const catlass = draftInvocation.value === "catlass_torch";
    if (!/^[A-Za-z_][A-Za-z0-9_-]{0,62}$/.test(name)) {
      throw new Error("算子名称以英文字母或下划线开头，最多 63 个字符，可包含字母、数字、下划线和短横线。");
    }
    if (!dtypes.length) throw new Error("请至少选择一种数据类型。");
    if (!arch || !cann) throw new Error("请填写 NPU 架构和 CANN 版本。");
    const definition = {
      op_name: name,
      family: draftFamily.value,
      operation: draftOperation.value === "silu_add" ? "fused_silu_add" : draftOperation.value,
      dtypes,
      invocation_kind: draftInvocation.value === "direct_torch" || catlass ? "direct" : "aclnn_registry",
      framework: draftInvocation.value === "aclnn_host" ? "aclnn_host" : "torch_npu",
      target: {chip: draftChip.value, npu_arch: arch, cann_version: cann},
    };
    if (!custom && draftWorkload.value === "benchmark") definition.workload_profile = "benchmark";
    if (catlass) definition.implementation_kind = "catlass";
    if (custom || draftRefOrigin.value === "user_supplied") {
      if (!draftRefCode.value.trim()) throw new Error("请填写自定义 reference.py。");
      definition.reference_origin = "user_supplied";
      definition.reference_code = draftRefCode.value;
    }
    if (custom) {
      definition.semantics = draftSemantics.value.trim();
      if (!definition.semantics) throw new Error("请填写算子语义。");
      definition.inputs = readDraftObjects(draftTensorInputs, "输入张量");
      definition.case_specs = readDraftObjects(draftCases, "用例");
      if (draftScalars.value.trim()) definition.scalar_params = readDraftObjects(draftScalars, "固定标量参数", true);
    }
    return definition;
  }

  function syncDraft() {
    for (const input of draftInputs) input.disabled = draftPending;
    const custom = draftFamily.value === "custom_op";
    draftWorkloadField.hidden = custom;
    draftRefOrigin.disabled = draftPending || custom;
    draftRefCodeField.hidden = !custom && draftRefOrigin.value !== "user_supplied";
    draftRefCode.setAttribute("aria-required", String(!draftRefCodeField.hidden));
    draftCreate.disabled = draftPending;
    draftConfirm.disabled = draftPending || operatorDraft?.status !== "reviewable";
    draftSubmit.disabled = draftPending || operatorDraft?.status !== "confirmed";
    draftSubmit.textContent = draftInvocation.value === "aclnn_host" ? "登记离线工程" : "登记为可运行工程";
  }

  function renderDraftFiles(title, files) {
    const section = document.createElement("section");
    const list = document.createElement("ul");
    list.className = "operator-draft-files";
    for (const [path, digest] of files) {
      const item = document.createElement("li");
      item.append(line("code", path));
      if (digest) {
        const hash = line("code", digest.slice(0, 12));
        hash.title = `SHA-256 ${digest}`;
        item.append(" · ", hash);
      }
      list.append(item);
    }
    section.append(line("h4", title), list);
    return section;
  }

  function renderOfflinePlan(contract, inspection) {
    const plan = document.createElement("section");
    const steps = document.createElement("ol");
    const symbols = inspection.l2_symbols;
    steps.append(
      line("li", `使用 CANN ${contract.target.cann_version} 和目标架构 ${inspection.architecture} 配置 ${inspection.project_dir} 的 CMake 工程。`),
      line("li", `构建并将 ${inspection.install_component} 安装到独立前缀。`),
      line("li", `调用 ${symbols.get_workspace_size} 查询工作区大小和执行器。`),
      line("li", `按需分配工作区，调用 ${symbols.execute}，然后同步当前流。`),
    );
    plan.append(line("h4", "ACLNN Host 离线计划"), steps);
    return plan;
  }

  function renderOperatorDraft() {
    draftPreview.replaceChildren();
    draftPreview.hidden = !operatorDraft;
    if (!operatorDraft) return;
    const {draft_id, draft_digest, status, spec, contract, editable_files, trusted_files, project} = operatorDraft;
    const {chip, npu_arch, cann_version} = contract.target;
    let invocation = spec.implementation_kind === "catlass" ? "catlass_torch" : "direct_torch";
    if (spec.invocation_kind === "aclnn_registry") {
      invocation = spec.framework === "aclnn_host" ? "aclnn_host" : "aclnn_torch";
    }
    const invocationLabel = [...draftInvocation.options].find(option => option.value === invocation).textContent;
    const customReference = contract.reference_origin === "user_supplied";
    const matmulInputs = draftOperations.matmul.includes(contract.operation) ? contract.case_specs?.[0]?.input_shapes?.length : 0;
    const inputCount = spec.inputs?.length || matmulInputs;
    const outputCount = spec.outputs?.length || (matmulInputs ? 1 : 0);
    const id = line("p", "草稿编号 ");
    const digest = line("p", "草稿 SHA-256 ");
    id.append(line("code", draft_id));
    digest.append(line("code", draft_digest));
    draftPreview.append(
      line("h4", `${spec.operator_id} · ${draftStates[status]}`), id, digest,
      line("p", `目标 ${chip} · ${npu_arch} · CANN ${cann_version}`),
      line("p", invocationLabel),
      line("p", `${contract.operation} · ${spec.attributes.dtypes.join("、")}`),
    );
    if (contract.workload_profile === "benchmark") {
      draftPreview.append(line("p", "用例规模：性能压测（1M / 512³ Cube）"));
    }
    if (inputCount && outputCount) {
      draftPreview.append(line("p", `输入张量 ${inputCount} 个 · 输出张量 ${outputCount} 个`));
    }
    draftPreview.append(
      line("p", customReference
        ? "参考实现为自定义 reference.py，评测强制使用严格 CPU Oracle 沙箱（--oracle-isolation required）。"
        : "参考实现为内置公式。"),
      renderDraftFiles("可编辑源码", editable_files.map(path => [path])),
      renderDraftFiles("冻结文件", Object.entries(trusted_files)),
    );
    if (!project) return;
    if (invocation === "aclnn_host" && project.adapter_inspection) {
      draftPreview.append(renderOfflinePlan(contract, project.adapter_inspection));
    }
    const receipt = document.createElement("section");
    showReceipt(project, receipt);
    draftPreview.append(receipt);
  }

  async function requestOperatorDraft(path, payload, progress, existing = operatorDraft) {
    draftPending = true;
    syncDraft();
    draftFeedback.textContent = progress;
    try {
      const draft = await api(path, payload);
      if (path !== "/operator-drafts" && (draft.draft_id !== existing.draft_id || draft.draft_digest !== existing.draft_digest)) {
        throw new Error("返回的草稿摘要已变化，请重新生成预览。");
      }
      if (draft.project) {
        const {workspace_id} = await session();
        if (draft.project.workspace_id !== workspace_id) throw new Error("工作台身份已变化，请刷新此页。");
        refreshRegisteredProject(draft.project);
      }
      operatorDraft = draft;
      renderOperatorDraft();
      draftFeedback.textContent = draftStates[draft.status];
    } catch (error) {
      draftFeedback.textContent = error?.message || String(error);
    } finally {
      draftPending = false;
      syncDraft();
    }
  }

  function invalidateDraft() {
    operatorDraft = null;
    draftFeedback.textContent = "";
    renderOperatorDraft();
    syncDraft();
  }

  draftPanel.addEventListener("input", event => {
    if (event.target.matches(draftInputSelector)) invalidateDraft();
  });
  draftRefOrigin.addEventListener("change", invalidateDraft);
  draftFamily.addEventListener("change", () => {
    const family = draftFamily.value;
    const custom = family === "custom_op";
    draftOperation.replaceChildren(...draftOperations[family].map(value => new Option(value, value)));
    for (const option of draftInvocation.options) {
      option.disabled = option.value === "catlass_torch" ? !custom && family !== "matmul"
        : custom && option.value.startsWith("aclnn_");
    }
    if (draftInvocation.selectedOptions[0]?.disabled) draftInvocation.value = "direct_torch";
    if (custom && draftCustomFields.hidden) {
      previousReferenceOrigin = draftRefOrigin.value;
      draftRefOrigin.value = "user_supplied";
    } else if (!custom && !draftCustomFields.hidden) {
      draftRefOrigin.value = previousReferenceOrigin;
    }
    draftCustomFields.hidden = !custom;
    invalidateDraft();
  });
  draftChip.addEventListener("change", () => {
    draftArch.value = draftArches[draftChip.value];
    invalidateDraft();
  });
  draftPanel.addEventListener("keydown", event => {
    if (event.key !== "Enter" || !event.target.matches("input:not([type=checkbox])")) return;
    event.preventDefault();
    draftCreate.click();
  });
  draftCreate.addEventListener("click", () => {
    try {
      void requestOperatorDraft("/operator-drafts", readDraftDefinition(), "正在生成算子草稿…");
    } catch (error) {
      draftFeedback.textContent = error.message;
    }
  });
  draftConfirm.addEventListener("click", () => {
    const {draft_id, draft_digest} = operatorDraft;
    void requestOperatorDraft(`/operator-drafts/${encodeURIComponent(draft_id)}/confirm`,
      {draft_digest}, "正在冻结已核对的草稿摘要…");
  });
  draftSubmit.addEventListener("click", () => {
    void requestOperatorDraft(`/operator-drafts/${encodeURIComponent(operatorDraft.draft_id)}/submit`, {}, "正在登记工程…");
  });

  function syncSelection() {
    folder.disabled = single.disabled = source.disabled = metric.disabled = busy;
    pickFile.disabled = pickFolder.disabled = busy || picking;
    submit.disabled = busy || !(nativeSelection?.ready || droppedSelection || folder.files.length || single.files.length);
  }

  function selectionChanged(event) {
    const other = event.currentTarget === folder ? single : folder;
    if (!event.currentTarget.files.length) {
      syncSelection();
      return;
    }
    other.value = "";
    clearCreationProject();
    nativeSelection = droppedSelection = lastReceipt = null;
    localPath.hidden = true;
    localPath.textContent = "";
    const current = ++revision;
    syncSelection();
    result.replaceChildren();
    clearResearch();
    listResearchFiles(current).catch(error => {
      if (current === revision) result.textContent = error.message;
    });
  }

  async function selectNativePath(path) {
    if (busy) {
      desktopContextFeedback("请等当前工程接入完成后再选择新路径。", true);
      return;
    }
    clearCreationProject();
    const current = ++revision;
    nativeSelection = {path, ready: false};
    droppedSelection = lastReceipt = null;
    folder.value = single.value = "";
    localPath.textContent = path;
    localPath.hidden = false;
    clearResearch();
    syncSelection();
    result.textContent = "正在读取本地工程…";
    try {
      const {workspace_id} = await session();
      if (current !== revision) return;
      const inspection = await api("/desktop/inspect-local-project", {path, workspace_id});
      if (current !== revision) return;
      const editable = inspection.editable_sources ?? [];
      source.append(...editable.map(file => new Option(file, file)));
      research.hidden = !editable.length;
      result.textContent = inspection.message || "已读取，选择接入此工程以继续。";
      nativeSelection.ready = true;
    } catch (error) {
      if (current === revision) result.textContent = error?.message || String(error);
    } finally {
      if (current === revision) syncSelection();
    }
  }

  async function pickNativePath(directory) {
    if (picking || busy || formPending) return;
    picking = true;
    syncSelection();
    const current = revision;
    const defaultPath = nativeSelection?.path;
    try {
      const path = directory
        ? await desktopInvoke("desktop_pick_folder", {title: "选择工程目录", defaultPath})
        : await pickDesktopFile("选择算子源码或官方空工程", "算子源码或题包", desktopProjectExtensions, defaultPath);
      if (path && current === revision && intake.open && !formPending) void selectNativePath(path);
    } catch (error) {
      if (current === revision) result.textContent = error?.message || String(error);
    } finally {
      picking = false;
      syncSelection();
    }
  }

  if (isDesktopApp()) {
    for (const label of intake.querySelectorAll("[data-browser-intake]")) label.hidden = true;
    document.querySelector("#project-intake-local").hidden = false;
    pickFile.addEventListener("click", () => void pickNativePath(false));
    pickFolder.addEventListener("click", () => void pickNativePath(true));
    intake.addEventListener("desktop-project-path", (event) => void selectNativePath(event.detail));
  }
  folder.addEventListener("change", selectionChanged);
  single.addEventListener("change", selectionChanged);
  source.addEventListener("change", () => { metricField.hidden = !source.value; });
  intake.addEventListener("toggle", () => workspaceChat.mainUi?.intakeButton.setAttribute("aria-expanded", String(intake.open)));
  intake.addEventListener("project-intake-context", () => {
    if (lastReceipt) showReceipt(lastReceipt);
    if (operatorDraft?.project) renderOperatorDraft();
  });

  async function readDirectory(root) {
    const files = [];
    let bytes = 0;
    async function collect(entry, parts) {
      if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        bytes += file.size;
        if (files.length >= fileLimit || bytes > projectLimit) throw new Error(projectLimitMessage);
        files.push({file, parts});
        return;
      }
      if (!entry.isDirectory || excluded.has(entry.name.toLowerCase())) return;
      const reader = entry.createReader();
      let children;
      do {
        children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        for (const child of children) await collect(child, [...parts, child.name]);
      } while (children.length);
    }
    await collect(root, [root.name]);
    return files;
  }

  function browserFileDrag(event) {
    return !isDesktopApp() && eveAssistantFirst() && !dialog.open && event.dataTransfer?.types.includes("Files");
  }

  document.addEventListener("dragover", event => {
    if (!browserFileDrag(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  });
  document.addEventListener("drop", async event => {
    if (!browserFileDrag(event)) return;
    event.preventDefault();
    if (busy) return;
    openAssistantIntake(null, true);
    const files = [...event.dataTransfer.files];
    const entries = [...event.dataTransfer.items].filter(item => item.kind === "file");
    const root = entries[0]?.webkitGetAsEntry?.();
    const current = ++revision;
    nativeSelection = droppedSelection = lastReceipt = null;
    folder.value = single.value = "";
    clearResearch();
    syncSelection();
    result.textContent = "正在读取拖入的材料…";
    try {
      if (entries.length > 1 || files.length > 1) throw new Error("每次请拖入一个源码、题包或工程目录。");
      const dropped = root?.isDirectory ? {entries: await readDirectory(root)} : {single: files[0]};
      if (revision !== current) return;
      droppedSelection = dropped;
      await listResearchFiles(current);
    } catch (error) {
      if (revision === current) {
        droppedSelection = null;
        result.textContent = error.message;
      }
    } finally {
      if (revision === current) syncSelection();
    }
  });

  async function importBrowserProject(workspace_id, options) {
    const {title, files} = selected();
    const upload = [];
    for (const {file, parts} of files) {
      upload.push({path: parts.slice(1).join("/"), content: await readFile(file)});
    }
    const input = {workspace_id, title, files: upload};
    const body = {...input, ...options};
    if (new Blob([JSON.stringify(body)]).size > bodyLimit) throw new Error(bodyLimitMessage);
    const project = await api("/project-import", body);
    if (project.workspace_id !== workspace_id) throw new Error("工作台身份已变化，请刷新此页。");
    if (project.status === "awaiting_model_author") {
      return api("/agent-bootstrap", {...input, title: project.title});
    }
    return project;
  }

  async function importSelection(contractChoice, candidate) {
    if (busy || formPending || submit.disabled) return;
    busy = true;
    lastReceipt = null;
    syncSelection();
    const current = revision;
    const path = nativeSelection?.path;
    result.textContent = "正在读取并接入工程…";
    try {
      const choice = !candidate && source.value ? { source_file: source.value, metric: metric.value } : null;
      const { workspace_id } = await session();
      if (current !== revision) return;
      const options = {...(choice ? {research: choice} : {}), ...(contractChoice ? {contract_choice: contractChoice} : {}),
        ...(candidate ? {research_source: candidate.source_file, target_sources: candidate.target_sources} : {})};
      const project = path
        ? await api("/desktop/import-local-project", {path, workspace_id, ...options})
        : await importBrowserProject(workspace_id, options);
      if (project.workspace_id !== workspace_id) throw new Error("工作台身份已变化，请刷新此页。");
      refreshRegisteredProject(project);
      if (current === revision) {
        lastReceipt = project;
        showReceipt(project);
      }
    } catch (error) {
      if (current === revision) result.textContent = error?.message || String(error);
    } finally {
      busy = false;
      syncSelection();
    }
  }
  submit.addEventListener("click", () => importSelection());
  syncSelection();
  syncDraft();
})();
