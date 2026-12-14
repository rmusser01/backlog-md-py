    let draggedTaskId = null;
    const taskDialog = document.getElementById("task-dialog");
    const checklistMessage = document.getElementById("task-dialog-checklist-message");
    const taskCreateDialog = document.getElementById("task-create-dialog");
    const taskCreateForm = document.getElementById("task-create-form");
    const taskEditDialog = document.getElementById("task-edit-dialog");
    const taskEditForm = document.getElementById("task-edit-form");
    const taskEditMessage = document.getElementById("task-edit-message");
    let taskEditBaseline;
    const taskArchiveDialog = document.getElementById("task-archive-dialog");
    const taskArchiveConfirm = document.getElementById("task-archive-confirm");
    const configSettingsDialog = document.getElementById("config-settings-dialog");
    const configSettingsForm = document.getElementById("config-settings-form");
    const configStatusAddInput = document.getElementById("config-status-add");
    const configStatusAddButton = document.getElementById("config-status-add-button");
    const dodDefaultsDialog = document.getElementById("dod-defaults-dialog");
    const dodDefaultsForm = document.getElementById("dod-defaults-form");
    const serviceStatusDialog = document.getElementById("service-status-dialog");
    const serviceShutdownConfirm = document.getElementById("service-shutdown-confirm");
    const documentsDialog = document.getElementById("documents-dialog");
    const decisionsDialog = document.getElementById("decisions-dialog");
    const milestonesDialog = document.getElementById("milestones-dialog");
    const milestoneCreateForm = document.getElementById("milestone-create-form");
    const milestoneEditForm = document.getElementById("milestone-edit-form");
    const milestoneArchiveButton = document.getElementById("milestone-archive");
    const milestoneRemoveButton = document.getElementById("milestone-remove");
    const boardElement = document.querySelector("[data-board-revision]");
    const boardStatus = document.getElementById("board-status");
    const boardRefreshIntervalMs = 5000;
    let currentBoardRevision = boardElement?.dataset.boardRevision || "";
    let boardRefreshInFlight = false;
    let boardRefreshTimer = null;
    let boardRevisionEvents = null;
    let pendingBoardRevision = "";
    let milestones = [];
    let selectedMilestoneKey = "";
    let milestoneLoadGeneration = 0;
    let statusRows = [];
    const statusKeyByName = new Map();
    let configDefaultStatus = "";
    let configDefaultStatusKey = "";
    let configSettingsLoadGeneration = 0;
    let statusAddInFlight = false;
    const richEditorSources = new WeakMap();

    function setText(id, value) {
      const element = document.getElementById(id);
      if (element) element.textContent = value || "—";
    }

    function milestoneDetailText(task) {
      if (!task.milestone) return "";
      if (task.milestoneUnknown) return `Unknown: ${task.milestone}`;
      const title = task.milestoneTitle || task.milestone;
      return task.milestoneArchived ? `${title} (archived)` : title;
    }

    function selectTaskStatus(task) {
      const select = taskEditForm?.elements.status;
      if (!(select instanceof HTMLSelectElement)) return;
      select.querySelectorAll("[data-stored-status]").forEach((option) => option.remove());
      const raw = task.status || "";
      if (!raw) {
        taskEditForm.elements.status.value = "";
        return;
      }
      const exact = Array.from(select.options).some((option) => option.value === raw);
      if (!exact) {
        const option = document.createElement("option");
        option.value = raw;
        option.dataset.storedStatus = "true";
        option.textContent = raw;
        select.appendChild(option);
      }
      taskEditForm.elements.status.value = raw;
    }

    function selectTaskMilestone(task) {
      const select = taskEditForm?.elements.milestone;
      if (!(select instanceof HTMLSelectElement)) return;
      select.querySelectorAll("[data-stored-milestone]").forEach((option) => option.remove());
      const raw = task.milestone || "";
      if (!raw) {
        taskEditForm.elements.milestone.value = "";
        return;
      }
      const exact = Array.from(select.options).some((option) => option.value === raw);
      if (!exact) {
        const option = document.createElement("option");
        option.value = raw;
        option.dataset.storedMilestone = "true";
        const title = task.milestoneTitle || raw;
        if (task.milestoneUnknown) option.textContent = `Unknown: ${raw}`;
        else if (task.milestoneArchived) option.textContent = `${title} (archived)`;
        else option.textContent = `${title} (stored as ${raw})`;
        select.appendChild(option);
      }
      taskEditForm.elements.milestone.value = raw;
    }

    function setHtml(id, value) {
      const element = document.getElementById(id);
      if (element) element.innerHTML = value || '<p class="markdown-empty">No content</p>';
    }

    function showBoardMessage(message) {
      if (boardStatus) boardStatus.textContent = message || "";
    }

    async function responseErrorMessage(response, fallback) {
      try {
        const payload = await response.json();
        return payload.error || fallback;
      } catch (error) {
        return fallback;
      }
    }

    function showMilestoneMessage(message) {
      const status = document.getElementById("milestone-message");
      if (status) status.textContent = message || "";
    }

    function showConfigStatusMessage(message) {
      const status = document.getElementById("config-status-message");
      if (status) status.textContent = message || "";
    }

    function statusKey(value) {
      return String(value || "").trim().normalize("NFC").toUpperCase().toLowerCase();
    }

    function statusRowKey(row) {
      if (statusKeyByName.has(row.name)) return statusKeyByName.get(row.name);
      if (typeof row.key === "string") return row.key;
      return statusKey(row.name);
    }

    function canonicalStatusName(value, key = statusKey(value)) {
      const raw = String(value || "");
      const exact = statusRows.find((row) => row.name === raw);
      if (exact) return exact.name;
      const match = statusRows.find((row) => statusRowKey(row) === key);
      return match?.name || String(value || "");
    }

    function renderStatusRows() {
      const container = document.getElementById("config-status-rows");
      const select = configSettingsForm?.elements.defaultStatus;
      if (!container || !select) return [];
      const renderedRows = [];
      configDefaultStatus = canonicalStatusName(configDefaultStatus, configDefaultStatusKey);
      const defaultRow = statusRows.find((row) => row.name === configDefaultStatus);
      if (defaultRow) configDefaultStatusKey = statusRowKey(defaultRow);
      container.replaceChildren();
      select.replaceChildren();
      statusRows.forEach((row, index) => {
        const option = document.createElement("option");
        option.value = row.name;
        option.textContent = row.name;
        select.appendChild(option);

        const item = document.createElement("div");
        item.className = "status-row";
        const summary = document.createElement("div");
        summary.className = "status-row-summary";
        const name = document.createElement("span");
        name.className = "status-row-name";
        name.textContent = row.name;
        const details = document.createElement("span");
        details.className = "status-row-meta";
        const usage = document.createElement("span");
        usage.textContent = row.taskCount === 1 ? "1 task" : `${row.taskCount} tasks`;
        const state = document.createElement("span");
        state.className = "status-row-state";
        const isDefault = row.name === configDefaultStatus;
        state.textContent = isDefault ? "Default status" : row.taskCount > 0 ? "In use" : "Available";
        details.append(usage, state);
        summary.append(name, details);

        const actions = document.createElement("div");
        actions.className = "status-row-actions";
        const up = document.createElement("button");
        up.type = "button";
        up.textContent = "Up";
        up.setAttribute("aria-label", `Move ${row.name} up`);
        up.disabled = index === 0;
        up.addEventListener("click", () => moveStatus(index, -1));
        const down = document.createElement("button");
        down.type = "button";
        down.textContent = "Down";
        down.setAttribute("aria-label", `Move ${row.name} down`);
        down.disabled = index === statusRows.length - 1;
        down.addEventListener("click", () => moveStatus(index, 1));
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "Remove";
        remove.setAttribute("aria-label", `Remove ${row.name}`);
        remove.disabled = isDefault || row.taskCount > 0;
        remove.addEventListener("click", () => removeStatus(index));
        actions.append(up, down, remove);
        renderedRows.push({up, down, remove});
        item.append(summary, actions);
        container.appendChild(item);
      });
      if (configDefaultStatus && !statusRows.some((row) => row.name === configDefaultStatus)) {
        const option = document.createElement("option");
        option.value = configDefaultStatus;
        option.textContent = configDefaultStatus;
        select.appendChild(option);
      }
      select.value = configDefaultStatus;
      return renderedRows;
    }

    function focusStatusRowControl(renderedRows, index, preferred) {
      const controls = renderedRows[index];
      const order = preferred === "up"
        ? ["up", "down", "remove"]
        : preferred === "down"
          ? ["down", "up", "remove"]
          : ["remove", "up", "down"];
      const target = order.map((action) => controls?.[action]).find((control) => control && !control.disabled)
        || [configSettingsForm?.elements.defaultStatus, configStatusAddInput]
          .find((control) => control && !control.disabled);
      target?.focus();
    }

    async function addStatus(value) {
      const generation = configSettingsLoadGeneration;
      const name = String(value || "").trim();
      if (!name) {
        showConfigStatusMessage("Enter a status name.");
        return false;
      }
      let key;
      try {
        const response = await fetch(`/api/settings/status-key?value=${encodeURIComponent(name)}`);
        if (generation !== configSettingsLoadGeneration) return false;
        if (!response.ok) {
          const message = await responseErrorMessage(response, "Unable to check the status name");
          if (generation !== configSettingsLoadGeneration) return false;
          showConfigStatusMessage(message);
          return false;
        }
        const payload = await response.json();
        if (generation !== configSettingsLoadGeneration) return false;
        if (typeof payload.key !== "string") throw new Error("Unable to check the status name");
        key = payload.key;
      } catch (error) {
        if (generation === configSettingsLoadGeneration) {
          showConfigStatusMessage(error instanceof Error ? error.message : "Unable to check the status name");
        }
        return false;
      }
      if (statusRows.some((row) => statusRowKey(row) === key)) {
        showConfigStatusMessage(`A status named “${name}” already exists.`);
        return false;
      }
      statusRows.push({name, taskCount: 0});
      statusKeyByName.set(name, key);
      showConfigStatusMessage("");
      renderStatusRows();
      return true;
    }

    function moveStatus(index, offset) {
      const target = index + offset;
      if (index < 0 || index >= statusRows.length || target < 0 || target >= statusRows.length) return false;
      const [row] = statusRows.splice(index, 1);
      statusRows.splice(target, 0, row);
      const renderedRows = renderStatusRows();
      focusStatusRowControl(renderedRows, target, offset < 0 ? "up" : "down");
      showConfigStatusMessage(`Moved ${row.name} to position ${target + 1} of ${statusRows.length}.`);
      return true;
    }

    function removeStatus(index) {
      const row = statusRows[index];
      if (!row) return false;
      if (row.name === configDefaultStatus) {
        showConfigStatusMessage("Choose a different default status before removing this one.");
        return false;
      }
      if (row.taskCount > 0) {
        showConfigStatusMessage("Move its active tasks before removing this status.");
        return false;
      }
      statusRows.splice(index, 1);
      statusKeyByName.delete(row.name);
      const renderedRows = renderStatusRows();
      focusStatusRowControl(renderedRows, Math.min(index, statusRows.length - 1), "remove");
      const remaining = statusRows.length === 1 ? "1 status remains." : `${statusRows.length} statuses remain.`;
      showConfigStatusMessage(`Removed ${row.name}. ${remaining}`);
      return true;
    }

    async function addStatusFromInput() {
      if (!configStatusAddInput || statusAddInFlight) return;
      const generation = configSettingsLoadGeneration;
      statusAddInFlight = true;
      configStatusAddInput.disabled = true;
      if (configStatusAddButton) configStatusAddButton.disabled = true;
      const submittedName = configStatusAddInput.value;
      let added = false;
      try {
        added = await addStatus(submittedName);
        if (added && configStatusAddInput.value === submittedName) configStatusAddInput.value = "";
      } finally {
        statusAddInFlight = false;
        configStatusAddInput.disabled = false;
        if (configStatusAddButton) configStatusAddButton.disabled = false;
      }
      if (generation === configSettingsLoadGeneration && configSettingsDialog?.open) {
        configStatusAddInput.focus();
      }
    }

    function setMilestoneBusy(control, busy) {
      if (control) control.disabled = busy;
    }

    function dueDateInputValue(value) {
      return value ? String(value).replace(" ", "T").slice(0, 16) : "";
    }

    function selectedMilestone() {
      return milestones.find((record) => selectedMilestoneKey === record.selectionKey);
    }

    function renderMilestoneLists() {
      const activeList = document.getElementById("milestone-active-list");
      const archivedList = document.getElementById("milestone-archived-list");
      if (!activeList || !archivedList) return;
      activeList.replaceChildren();
      archivedList.replaceChildren();
      const appendRecords = (list, records, emptyMessage) => {
        if (records.length === 0) {
          renderEmptyReadonlyList(list, emptyMessage);
          return;
        }
        records.forEach((record) => {
          const item = document.createElement("li");
          const button = document.createElement("button");
          button.type = "button";
          button.dataset.milestoneSelectionKey = record.selectionKey;
          button.setAttribute("aria-pressed", selectedMilestoneKey === record.selectionKey ? "true" : "false");
          const title = document.createElement("span");
          title.className = "readonly-list-title";
          title.textContent = record.title || "Untitled";
          const meta = document.createElement("span");
          meta.className = "readonly-list-meta";
          meta.textContent = [record.id || "Legacy", record.dueDate].filter(Boolean).join(" · ");
          const selectedMarker = document.createElement("span");
          selectedMarker.className = "milestone-selected-marker";
          selectedMarker.textContent = "Selected";
          selectedMarker.setAttribute("aria-hidden", "true");
          selectedMarker.hidden = selectedMilestoneKey !== record.selectionKey;
          button.append(title, meta, selectedMarker);
          button.addEventListener("click", () => selectMilestone(record.selectionKey));
          item.appendChild(button);
          list.appendChild(item);
        });
      };
      appendRecords(
        activeList,
        milestones.filter((record) => !record.archived),
        "No active milestones. Create one with the form.",
      );
      appendRecords(
        archivedList,
        milestones.filter((record) => record.archived),
        "No archived milestones",
      );
    }

    function selectMilestone(key) {
      selectedMilestoneKey = key || "";
      const record = milestones.find((record) => selectedMilestoneKey === record.selectionKey);
      const editor = document.getElementById("milestone-editor");
      if (editor) editor.hidden = !record;
      document.querySelectorAll(".milestone-list button").forEach((button) => {
        const isSelected = button.dataset.milestoneSelectionKey === selectedMilestoneKey;
        button.setAttribute("aria-pressed", isSelected ? "true" : "false");
        const selectedMarker = button.querySelector(".milestone-selected-marker");
        if (selectedMarker) selectedMarker.hidden = !isSelected;
      });
      if (!record || !milestoneEditForm) return;
      setText("milestone-editor-title", record.title || "Milestone details");
      setText("milestone-editor-id", record.id);
      setText("milestone-editor-format", record.format);
      setText("milestone-editor-path", record.path);
      setText("milestone-editor-references", String(record.taskReferenceCount ?? 0));
      const readOnly = Boolean(record.archived);
      milestoneEditForm.elements.title.value = record.title || "";
      milestoneEditForm.elements.title.readOnly = readOnly;
      milestoneEditForm.elements.description.value = record.description || "";
      milestoneEditForm.elements.description.readOnly = readOnly;
      const dueDate = milestoneEditForm.elements.dueDate;
      dueDate.value = dueDateInputValue(record.dueDate);
      dueDate.disabled = readOnly || record.format === "legacy";
      const legacyDueNote = document.getElementById("milestone-legacy-due-note");
      if (legacyDueNote) legacyDueNote.hidden = record.format !== "legacy";
      const archiveButton = milestoneArchiveButton;
      const removeButton = milestoneRemoveButton;
      const editSubmit = document.getElementById("milestone-edit-submit");
      if (archiveButton) archiveButton.hidden = readOnly;
      if (removeButton) removeButton.hidden = readOnly;
      if (editSubmit) editSubmit.hidden = readOnly;
      const archivedNote = document.getElementById("milestone-archived-note");
      if (archivedNote) archivedNote.hidden = !readOnly;
      const removeOptions = document.getElementById("milestone-remove-options");
      if (removeOptions) removeOptions.hidden = readOnly || !(record.taskReferenceCount > 0);
      milestoneEditForm.querySelectorAll('input[name="taskHandling"]').forEach((input) => {
        input.checked = false;
      });
    }

    async function loadMilestones(completedAction = "") {
      const generation = ++milestoneLoadGeneration;
      try {
        const response = await fetch("/api/milestones", {
          headers: {"Accept": "application/json"},
          cache: "no-store",
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to load milestones"));
        }
        const payload = await response.json();
        if (generation !== milestoneLoadGeneration) return false;
        milestones = Array.isArray(payload.milestones) ? payload.milestones : [];
        if (!milestones.some((record) => selectedMilestoneKey === record.selectionKey)) {
          selectedMilestoneKey = "";
        }
        renderMilestoneLists();
        selectMilestone(selectedMilestoneKey);
        return true;
      } catch (error) {
        if (generation !== milestoneLoadGeneration) return false;
        const message = error instanceof Error ? error.message : "Unable to load milestones";
        showMilestoneMessage(
          completedAction
            ? `${completedAction}, but the list could not be refreshed: ${message}`
            : message,
        );
        return false;
      }
    }

    async function openMilestones() {
      showMilestoneMessage("");
      if (milestonesDialog?.showModal) milestonesDialog.showModal();
      else milestonesDialog?.setAttribute("open", "open");
      const loaded = await loadMilestones();
      if (loaded && !selectedMilestoneKey) milestoneCreateForm?.elements.title.focus();
    }

    async function sortColumn(button) {
      const column = button.closest("[data-status]");
      const status = column ? column.dataset.status : null;
      const sort = button.dataset.sort;
      const direction = button.dataset.direction || null;
      if (!status || !sort) return;
      button.disabled = true;
      showBoardMessage("");
      try {
        const response = await fetch("/api/tasks/sort", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({status, sort, direction}),
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to sort tasks"));
        }
        window.location.reload();
      } catch (error) {
        showBoardMessage(error instanceof Error ? error.message : "Unable to sort tasks");
        button.disabled = false;
      }
    }

    function readonlyListItem(title, meta, onClick) {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      const titleElement = document.createElement("span");
      titleElement.className = "readonly-list-title";
      titleElement.textContent = title || "Untitled";
      const metaElement = document.createElement("span");
      metaElement.className = "readonly-list-meta";
      metaElement.textContent = meta || "";
      button.append(titleElement, metaElement);
      button.addEventListener("click", onClick);
      item.appendChild(button);
      return item;
    }

    function renderEmptyReadonlyList(list, message) {
      list.replaceChildren();
      const empty = document.createElement("li");
      empty.className = "readonly-list-meta";
      empty.textContent = message;
      list.appendChild(empty);
    }

    const mermaidModuleUrl = (boardElement?.dataset.mermaidUrl || "").trim();
    const mermaidIntegrity = (boardElement?.dataset.mermaidSri || "").trim();
    let mermaidLoadPromise = null;

    function loadMermaidModule() {
      if (mermaidLoadPromise) return mermaidLoadPromise;
      if (mermaidModuleUrl.endsWith(".mjs")) {
        mermaidLoadPromise = import(mermaidModuleUrl).then((module) => module.default || module);
      } else {
        mermaidLoadPromise = new Promise((resolve, reject) => {
          if (window.mermaid) {
            resolve(window.mermaid);
            return;
          }
          const script = document.createElement("script");
          script.src = mermaidModuleUrl;
          if (mermaidIntegrity) {
            script.integrity = mermaidIntegrity;
            script.crossOrigin = "anonymous";
          }
          script.addEventListener("load", () => {
            window.mermaid ? resolve(window.mermaid) : reject(new Error("mermaid global not found"));
          });
          script.addEventListener("error", () => reject(new Error("failed to load mermaid")));
          document.head.appendChild(script);
        });
      }
      return mermaidLoadPromise;
    }

    async function renderMermaidDiagrams(root = document) {
      const diagrams = Array.from(root.querySelectorAll("[data-mermaid-diagram] .mermaid"));
      if (diagrams.length === 0) return;
      if (!mermaidModuleUrl) {
        diagrams.forEach((diagram) => {
          diagram.closest("[data-mermaid-diagram]")?.classList.add("mermaid-render-disabled");
        });
        return;
      }
      try {
        const mermaid = await loadMermaidModule();
        mermaid.initialize({startOnLoad: false, securityLevel: "strict"});
        await mermaid.run({nodes: diagrams});
      } catch (error) {
        console.error(error);
        mermaidLoadPromise = null;
        diagrams.forEach((diagram) => {
          diagram.closest("[data-mermaid-diagram]")?.classList.add("mermaid-render-failed");
        });
      }
    }

    function hasOpenDialog() {
      return Boolean(document.querySelector("dialog[open]"));
    }

    function handleBoardRevision(nextRevision) {
      if (!nextRevision || nextRevision === currentBoardRevision) return;
      if (hasOpenDialog()) {
        pendingBoardRevision = nextRevision;
        return;
      }
      window.location.reload();
    }

    async function pollBoardRevision() {
      if (!currentBoardRevision || boardRefreshInFlight) return;
      boardRefreshInFlight = true;
      try {
        const response = await fetch("/api/board", {
          headers: {"Accept": "application/json"},
          cache: "no-store",
        });
        if (!response.ok) {
          console.error(await response.text());
          return;
        }
        const payload = await response.json();
        handleBoardRevision(payload.revision);
      } catch (error) {
        console.error(error);
      } finally {
        boardRefreshInFlight = false;
      }
    }

    function startBoardRevisionPolling() {
      if (boardRefreshTimer) return;
      boardRefreshTimer = window.setInterval(pollBoardRevision, boardRefreshIntervalMs);
    }

    function stopBoardRevisionPolling() {
      if (!boardRefreshTimer) return;
      window.clearInterval(boardRefreshTimer);
      boardRefreshTimer = null;
    }

    function closeBoardRevisionEvents() {
      if (!boardRevisionEvents) return;
      boardRevisionEvents.close();
      boardRevisionEvents = null;
    }

    function handleServiceShutdownEvent(payload) {
      stopBoardRevisionPolling();
      closeBoardRevisionEvents();
      if (serviceShutdownConfirm) serviceShutdownConfirm.disabled = true;
      const requestedAt = payload?.shutdownRequestedAt ? ` at ${payload.shutdownRequestedAt}` : "";
      setText("service-status-message", `Server shutdown was requested${requestedAt}.`);
    }

    function connectBoardRevisionEvents() {
      if (!("EventSource" in window)) return false;
      boardRevisionEvents = new EventSource("/api/board/events");
      boardRevisionEvents.addEventListener("revision", (event) => {
        try {
          const payload = JSON.parse(event.data || "{}");
          handleBoardRevision(payload.revision);
        } catch (error) {
          console.error(error);
        }
      });
      boardRevisionEvents.addEventListener("shutdown", (event) => {
        try {
          const payload = JSON.parse(event.data || "{}");
          handleServiceShutdownEvent(payload);
        } catch (error) {
          console.error(error);
        }
      });
      boardRevisionEvents.onerror = () => {
        if (boardRevisionEvents?.readyState === EventSource.CLOSED) {
          startBoardRevisionPolling();
        }
      };
      return true;
    }

    function setChecklistBusy(busy) {
      taskDialog.querySelectorAll("input[data-checklist-index]").forEach(control => {
        control.disabled = busy;
      });
    }

    function renderChecklist(id, items, section, mutable) {
      const list = document.getElementById(id);
      if (!list) return;
      list.replaceChildren();
      if (!items || items.length === 0) {
        const empty = document.createElement("li");
        empty.textContent = "No items";
        list.appendChild(empty);
        return;
      }
      items.forEach((item, index) => {
        const li = document.createElement("li");
        li.className = "checklist-item";
        const label = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = Boolean(item.checked);
        checkbox.disabled = !mutable;
        checkbox.setAttribute("data-checklist-section", section);
        checkbox.setAttribute("data-checklist-index", String(index + 1));
        if (mutable) checkbox.addEventListener("change", submitTaskChecklistState);
        const text = document.createElement("span");
        const itemId = item.itemId ? `#${item.itemId} ` : "";
        text.textContent = `${itemId}${item.text}`;
        label.appendChild(checkbox);
        label.appendChild(text);
        li.appendChild(label);
        list.appendChild(li);
      });
    }

    function renderRunHistoryEvents(events, issues) {
      const list = document.getElementById("task-dialog-run-history");
      if (!list) return;
      list.replaceChildren();
      const rows = [];
      (issues || []).forEach((issue) => {
        rows.push({
          title: issue.code || "run_history_issue",
          meta: issue.message || "",
        });
      });
      (events || []).forEach((event) => {
        rows.push({
          title: `${event.type || "run"} - ${event.result || "unknown"}`,
          meta: [event.timestamp, event.actor, event.summary].filter(Boolean).join(" - "),
        });
      });
      if (rows.length === 0) {
        renderEmptyReadonlyList(list, "No run history");
        return;
      }
      rows.forEach((row) => {
        const item = document.createElement("li");
        const title = document.createElement("span");
        title.className = "readonly-list-title";
        title.textContent = row.title;
        const meta = document.createElement("span");
        meta.className = "readonly-list-meta";
        meta.textContent = row.meta;
        item.append(title, meta);
        list.appendChild(item);
      });
    }

    function checklistText(items) {
      return (items || []).map((item) => item.text || "").filter(Boolean).join("\n");
    }

    function metadataList(value) {
      return String(value || "").split(/[\n,]/).map((item) => item.trim()).filter(Boolean);
    }

    async function openDocumentDetail(identifier) {
      const response = await fetch(`/api/docs/${encodeURIComponent(identifier)}`);
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const doc = await response.json();
      setText("document-detail-title", doc.title);
      setText("document-detail-path", doc.path);
      setText("document-detail-type", doc.type);
      setText("document-detail-tags", (doc.tags || []).join(", "));
      setHtml("document-detail", doc.contentHtml);
      renderMermaidDiagrams(documentsDialog || window.document);
    }

    function renderDocumentsList(documents) {
      const list = document.getElementById("documents-list");
      if (!list) return;
      if (!documents || documents.length === 0) {
        renderEmptyReadonlyList(list, "No documents");
        setText("document-detail-title", "Document detail");
        setText("document-detail-path", "");
        setText("document-detail-type", "");
        setText("document-detail-tags", "");
        setHtml("document-detail", "");
        return;
      }
      list.replaceChildren();
      documents.forEach((doc) => {
        const identifier = doc.id || doc.path;
        const metaParts = [doc.id, doc.path, doc.type].filter(Boolean);
        list.appendChild(readonlyListItem(doc.title, metaParts.join(" · "), () => openDocumentDetail(identifier)));
      });
      const first = documents[0];
      openDocumentDetail(first.id || first.path);
    }

    async function openDocuments() {
      const response = await fetch("/api/docs");
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      renderDocumentsList(await response.json());
      documentsDialog?.showModal();
    }

    async function openDecisionDetail(identifier) {
      const response = await fetch(`/api/decisions/${encodeURIComponent(identifier)}`);
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const decision = await response.json();
      setText("decision-detail-title", `${decision.id} - ${decision.title}`);
      setText("decision-detail-status", decision.status);
      setText("decision-detail-date", decision.date);
      setText("decision-detail-path", decision.path);
      setHtml("decision-detail-context", decision.contextHtml);
      setHtml("decision-detail-decision", decision.decisionHtml);
      setHtml("decision-detail-consequences", decision.consequencesHtml);
      setHtml("decision-detail-alternatives", decision.alternativesHtml);
      renderMermaidDiagrams(decisionsDialog || document);
    }

    function renderDecisionsList(decisions) {
      const list = document.getElementById("decisions-list");
      if (!list) return;
      if (!decisions || decisions.length === 0) {
        renderEmptyReadonlyList(list, "No decisions");
        setText("decision-detail-title", "Decision detail");
        setText("decision-detail-status", "");
        setText("decision-detail-date", "");
        setText("decision-detail-path", "");
        setHtml("decision-detail-context", "");
        setHtml("decision-detail-decision", "");
        setHtml("decision-detail-consequences", "");
        setHtml("decision-detail-alternatives", "");
        return;
      }
      list.replaceChildren();
      decisions.forEach((decision) => {
        const metaParts = [decision.id, decision.status, decision.date].filter(Boolean);
        list.appendChild(readonlyListItem(decision.title, metaParts.join(" · "), () => openDecisionDetail(decision.id)));
      });
      openDecisionDetail(decisions[0].id);
    }

    async function openDecisions() {
      const response = await fetch("/api/decisions");
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      renderDecisionsList(await response.json());
      decisionsDialog?.showModal();
    }

    function selectedRange(textarea) {
      const valueLength = textarea.value.length;
      const start = Number.isInteger(textarea.selectionStart) ? textarea.selectionStart : valueLength;
      const end = Number.isInteger(textarea.selectionEnd) ? textarea.selectionEnd : start;
      return {start, end};
    }

    function replaceMarkdownSelection(textarea, start, end, replacement, selectStart, selectEnd) {
      const value = textarea.value || "";
      textarea.value = value.slice(0, start) + replacement + value.slice(end);
      textarea.focus();
      textarea.setSelectionRange(selectStart, selectEnd);
      textarea.dispatchEvent(new Event("input", {bubbles: true}));
    }

    function applyMarkdownLineFormat(textarea, range, command) {
      const value = textarea.value || "";
      const lineStart = range.start === 0 ? 0 : value.lastIndexOf("\n", range.start - 1) + 1;
      const nextLineBreak = value.indexOf("\n", range.end);
      const lineEnd = nextLineBreak === -1 ? value.length : nextLineBreak;
      const segment = value.slice(lineStart, lineEnd);
      const placeholder = command === "heading" ? "Heading" : "List item";
      const lines = (segment || placeholder).split("\n");
      const replacement = lines.map((line, index) => {
        if (command === "heading") return line.startsWith("#") ? line : `## ${line}`;
        if (command === "numbered") return `${index + 1}. ${line}`;
        return `- ${line}`;
      }).join("\n");
      replaceMarkdownSelection(textarea, lineStart, lineEnd, replacement, lineStart, lineStart + replacement.length);
    }

    function applyMarkdownFormat(textarea, command) {
      if (!textarea || !command) return;
      const range = selectedRange(textarea);
      const value = textarea.value || "";
      const selected = value.slice(range.start, range.end);
      const inlineFormats = {
        bold: {prefix: "**", suffix: "**", placeholder: "bold text"},
        italic: {prefix: "*", suffix: "*", placeholder: "italic text"},
        code: {prefix: "`", suffix: "`", placeholder: "code"},
      };
      if (inlineFormats[command]) {
        const format = inlineFormats[command];
        const content = selected || format.placeholder;
        const replacement = `${format.prefix}${content}${format.suffix}`;
        const innerStart = range.start + format.prefix.length;
        replaceMarkdownSelection(textarea, range.start, range.end, replacement, innerStart, innerStart + content.length);
        return;
      }
      if (command === "link") {
        const content = selected || "link text";
        const replacement = `[${content}](url)`;
        const innerStart = range.start + 1;
        replaceMarkdownSelection(textarea, range.start, range.end, replacement, innerStart, innerStart + content.length);
        return;
      }
      if (command === "bullet" || command === "numbered" || command === "heading") {
        applyMarkdownLineFormat(textarea, range, command);
      }
    }

    function toolbarTextarea(button) {
      const toolbar = button.closest("[data-markdown-toolbar]");
      const container = toolbar ? toolbar.parentElement : null;
      return container ? container.querySelector("[data-markdown-input]") : null;
    }

    function markdownEditor(textarea) {
      return textarea ? textarea.closest("[data-markdown-editor]") : null;
    }

    function markdownPreviewPanel(textarea) {
      const editor = markdownEditor(textarea);
      return editor ? editor.querySelector("[data-markdown-preview-for]") : null;
    }

    function markdownRichPanel(textarea) {
      const editor = markdownEditor(textarea);
      return editor ? editor.querySelector("[data-markdown-rich-for]") : null;
    }

    function safeRichHref(href) {
      const rawValue = String(href || "");
      if (/[\u0000-\u001f\u007f]/.test(rawValue)) return "#";
      const value = rawValue.trim();
      if (!value) return "";
      const scheme = /^([a-z][a-z0-9+.-]*):/i.exec(value);
      if (scheme && !/^(https?|mailto)$/i.test(scheme[1])) return "#";
      return value;
    }

    function appendInlineMarkdown(parent, source) {
      const text = String(source || "");
      const tokenPattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|\*[^*]+\*)/g;
      let lastIndex = 0;
      let match;
      while ((match = tokenPattern.exec(text)) !== null) {
        if (match.index > lastIndex) parent.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
        parent.appendChild(inlineMarkdownNode(match[0]));
        lastIndex = match.index + match[0].length;
      }
      if (lastIndex < text.length) parent.appendChild(document.createTextNode(text.slice(lastIndex)));
    }

    function inlineMarkdownNode(token) {
      if (token.startsWith("**") && token.endsWith("**")) {
        const strong = document.createElement("strong");
        strong.textContent = token.slice(2, -2);
        return strong;
      }
      if (token.startsWith("`") && token.endsWith("`")) {
        const code = document.createElement("code");
        code.textContent = token.slice(1, -1);
        return code;
      }
      const linkMatch = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(token);
      if (linkMatch) {
        const link = document.createElement("a");
        link.textContent = linkMatch[1];
        link.href = safeRichHref(linkMatch[2]);
        return link;
      }
      if (token.startsWith("*") && token.endsWith("*")) {
        const emphasis = document.createElement("em");
        emphasis.textContent = token.slice(1, -1);
        return emphasis;
      }
      return document.createTextNode(token);
    }

    function appendRichParagraph(root, text) {
      const paragraph = document.createElement("p");
      appendInlineMarkdown(paragraph, text);
      if (!paragraph.childNodes.length) paragraph.appendChild(document.createElement("br"));
      root.appendChild(paragraph);
    }

    function appendRichList(root, lines, ordered) {
      const list = document.createElement(ordered ? "ol" : "ul");
      lines.forEach((line) => {
        const item = document.createElement("li");
        appendInlineMarkdown(item, line);
        list.appendChild(item);
      });
      root.appendChild(list);
    }

    function markdownToRichHtml(markdown) {
      const root = document.createElement("div");
      const lines = String(markdown || "").replace(/\r\n/g, "\n").split("\n");
      let index = 0;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          index += 1;
          continue;
        }
        const fence = /^```([^`]*)\s*$/.exec(line);
        if (fence) {
          const language = String(fence[1] || "").trim();
          const codeLines = [];
          index += 1;
          while (index < lines.length && !lines[index].startsWith("```")) {
            codeLines.push(lines[index]);
            index += 1;
          }
          if (index < lines.length) index += 1;
          const pre = document.createElement("pre");
          if (language) pre.dataset.codeLanguage = language;
          const code = document.createElement("code");
          code.textContent = codeLines.join("\n");
          pre.appendChild(code);
          root.appendChild(pre);
          continue;
        }
        const heading = /^(#{1,6})\s+(.*)$/.exec(line);
        if (heading) {
          const element = document.createElement("h" + heading[1].length);
          appendInlineMarkdown(element, heading[2]);
          root.appendChild(element);
          index += 1;
          continue;
        }
        if (/^[-*]\s+/.test(line)) {
          const items = [];
          while (index < lines.length && /^[-*]\s+/.test(lines[index])) {
            items.push(lines[index].replace(/^[-*]\s+/, ""));
            index += 1;
          }
          appendRichList(root, items, false);
          continue;
        }
        if (/^\d+\.\s+/.test(line)) {
          const items = [];
          while (index < lines.length && /^\d+\.\s+/.test(lines[index])) {
            items.push(lines[index].replace(/^\d+\.\s+/, ""));
            index += 1;
          }
          appendRichList(root, items, true);
          continue;
        }
        const paragraphLines = [];
        while (
          index < lines.length &&
          lines[index].trim() &&
          !/^```/.test(lines[index]) &&
          !/^(#{1,6})\s+/.test(lines[index]) &&
          !/^[-*]\s+/.test(lines[index]) &&
          !/^\d+\.\s+/.test(lines[index])
        ) {
          paragraphLines.push(lines[index]);
          index += 1;
        }
        appendRichParagraph(root, paragraphLines.join(" "));
      }
      if (!root.childNodes.length) appendRichParagraph(root, "");
      return root.innerHTML;
    }

    function inlineMarkdownFromNode(node) {
      if (node.nodeType === Node.TEXT_NODE) return node.textContent || "";
      if (node.nodeType !== Node.ELEMENT_NODE) return "";
      const element = node;
      const tag = element.tagName;
      if (tag === "BR") return "\n";
      const content = Array.from(element.childNodes).map(inlineMarkdownFromNode).join("");
      if (tag === "STRONG" || tag === "B") return `**${content}**`;
      if (tag === "EM" || tag === "I") return `*${content}*`;
      if (tag === "CODE" && element.closest("pre")) return element.textContent || "";
      if (tag === "CODE") return "`" + (element.textContent || "") + "`";
      if (tag === "A") return `[${content}](${safeRichHref(element.getAttribute("href") || "")})`;
      return content;
    }

    function richBlockToMarkdown(node) {
      if (node.nodeType === Node.TEXT_NODE) return (node.textContent || "").trim();
      if (node.nodeType !== Node.ELEMENT_NODE) return "";
      const element = node;
      const tag = element.tagName;
      if (/^H[1-6]$/.test(tag)) {
        return "#".repeat(Number(tag.slice(1))) + " " + inlineMarkdownFromNode(element).trim();
      }
      if (tag === "UL" || tag === "OL") {
        return Array.from(element.children)
          .filter((item) => item.tagName === "LI")
          .map((item, index) => (tag === "OL" ? `${index + 1}. ` : "- ") + inlineMarkdownFromNode(item).trim())
          .join("\n");
      }
      if (tag === "PRE") {
        const code = element.querySelector("code") || element;
        const language = element.dataset.codeLanguage || "";
        return "```" + language + "\n" + (code.textContent || "").replace(/\n$/, "") + "\n```";
      }
      return inlineMarkdownFromNode(element).trim();
    }

    function richHtmlToMarkdown(root) {
      if (!root) return "";
      return Array.from(root.childNodes)
        .map(richBlockToMarkdown)
        .filter((block) => block.length > 0)
        .join("\n\n")
        .trim();
    }

    function syncRichEditorToTextarea(textarea) {
      const editor = markdownEditor(textarea);
      const rich = markdownRichPanel(textarea);
      if (!textarea || !editor || !rich || editor.dataset.markdownMode !== "rich") return;
      const source = richEditorSources.get(rich);
      const markdown = source && rich.innerHTML === source.html ? source.markdown : richHtmlToMarkdown(rich);
      if (markdown === textarea.value) return;
      textarea.value = markdown;
      textarea.dispatchEvent(new Event("input", {bubbles: true}));
    }

    function syncAllRichEditors(root) {
      root?.querySelectorAll("[data-markdown-input]").forEach((textarea) => {
        syncRichEditorToTextarea(textarea);
      });
    }

    function setMarkdownEditorMode(textarea, mode) {
      const editor = markdownEditor(textarea);
      const preview = markdownPreviewPanel(textarea);
      const rich = markdownRichPanel(textarea);
      if (!editor || !preview || !rich) return;
      editor.dataset.markdownMode = mode;
      preview.hidden = mode !== "preview";
      rich.hidden = mode !== "rich";
      editor.querySelectorAll("[data-markdown-mode]").forEach((button) => {
        button.setAttribute("aria-selected", button.dataset.markdownMode === mode ? "true" : "false");
      });
    }

    async function renderMarkdownPreview(textarea) {
      if (!textarea) return false;
      syncRichEditorToTextarea(textarea);
      const preview = markdownPreviewPanel(textarea);
      if (!preview) return false;
      const response = await fetch("/api/markdown/preview", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({markdown: textarea.value || ""}),
      });
      if (!response.ok) {
        console.error(await response.text());
        return false;
      }
      const payload = await response.json();
      preview.innerHTML = payload.html || '<p class="markdown-empty">No content</p>';
      renderMermaidDiagrams(preview);
      return true;
    }

    function showMarkdownPreview(textarea) {
      syncRichEditorToTextarea(textarea);
      renderMarkdownPreview(textarea).then((rendered) => {
        if (rendered) setMarkdownEditorMode(textarea, "preview");
      });
    }

    function showMarkdownEdit(textarea) {
      syncRichEditorToTextarea(textarea);
      setMarkdownEditorMode(textarea, "edit");
      textarea?.focus();
    }

    function showMarkdownRich(textarea) {
      if (!textarea) return;
      const rich = markdownRichPanel(textarea);
      if (!rich) return;
      const markdown = textarea.value || "";
      rich.innerHTML = markdownToRichHtml(markdown);
      richEditorSources.set(rich, {html: rich.innerHTML, markdown});
      setMarkdownEditorMode(textarea, "rich");
      rich.focus();
    }

    function resetMarkdownEditors(root) {
      root?.querySelectorAll("[data-markdown-input]").forEach((textarea) => {
        const preview = markdownPreviewPanel(textarea);
        if (preview) preview.innerHTML = "";
        const rich = markdownRichPanel(textarea);
        if (rich) rich.innerHTML = "";
        setMarkdownEditorMode(textarea, "edit");
      });
    }

    async function openTaskDetails(taskId) {
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const task = await response.json();
      if (taskDialog) {
        taskDialog.dataset.taskId = task.id;
        taskDialog.dataset.revision = task.revision;
      }
      if (checklistMessage) checklistMessage.textContent = "";
      setText("task-dialog-title", `${task.id} - ${task.title}`);
      setText("task-dialog-status", task.status);
      setText("task-dialog-queue-category", task.queueCategory);
      setText("task-dialog-effective-status", task.effectiveStatus);
      setText("task-dialog-orchestration-version", String(task.orchestrationVersion ?? ""));
      setText("task-dialog-path", task.path);
      setText("task-dialog-created", task.createdDate);
      setText("task-dialog-updated", task.updatedDate);
      setText("task-dialog-priority", task.priority);
      setText("task-dialog-assignees", (task.assignees || []).join(", "));
      setText("task-dialog-labels", (task.labels || []).join(", "));
      setText("task-dialog-milestone", milestoneDetailText(task));
      setHtml("task-dialog-description-html", task.descriptionHtml);
      setHtml("task-dialog-implementation-notes", task.implementationNotesHtml);
      setHtml("task-dialog-final-summary", task.finalSummaryHtml);
      renderMermaidDiagrams(taskDialog || document);
      renderChecklist(
        "task-dialog-acceptance",
        task.acceptanceCriteria,
        "acceptanceCriteria",
        task.mutable === true,
      );
      renderChecklist(
        "task-dialog-dod",
        task.definitionOfDone,
        "definitionOfDone",
        task.mutable === true,
      );
      renderRunHistoryEvents(task.runHistoryEvents, task.runHistoryIssues);
      if (taskDialog && taskDialog.showModal) taskDialog.showModal();
      else if (taskDialog) taskDialog.setAttribute("open", "open");
    }

    async function openTaskEdit(taskId) {
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const task = await response.json();
      if (!taskEditForm) return;
      taskEditForm.dataset.taskId = task.id;
      taskEditForm.dataset.revision = task.revision;
      taskEditForm.elements.title.value = task.title || "";
      selectTaskStatus(task);
      taskEditForm.elements.priority.value = task.priority || "";
      selectTaskMilestone(task);
      taskEditForm.elements.assignees.value = (task.assignees || []).join(", ");
      taskEditForm.elements.labels.value = (task.labels || []).join(", ");
      taskEditForm.elements.description.value = task.description || "";
      taskEditForm.elements.acceptanceCriteria.value = checklistText(task.acceptanceCriteria);
      taskEditForm.elements.implementationNotes.value = task.implementationNotes || "";
      taskEditForm.elements.finalSummary.value = task.finalSummary || "";
      resetMarkdownEditors(taskEditForm);
      taskEditBaseline = new FormData(taskEditForm);
      if (taskEditMessage) taskEditMessage.textContent = "";
      setText("task-edit-title", `${task.id} - Edit task`);
      if (taskEditDialog && taskEditDialog.showModal) taskEditDialog.showModal();
      else if (taskEditDialog) taskEditDialog.setAttribute("open", "open");
    }

    async function openTaskArchive(taskId) {
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const task = await response.json();
      if (taskArchiveConfirm) taskArchiveConfirm.dataset.taskId = task.id;
      setText("task-archive-title", `${task.id} - Archive task`);
      setText("task-archive-name", task.title);
      if (taskArchiveDialog && taskArchiveDialog.showModal) taskArchiveDialog.showModal();
      else if (taskArchiveDialog) taskArchiveDialog.setAttribute("open", "open");
    }

    function openTaskCreate() {
      if (taskCreateForm) taskCreateForm.reset();
      resetMarkdownEditors(taskCreateForm);
      if (taskCreateDialog && taskCreateDialog.showModal) taskCreateDialog.showModal();
      else if (taskCreateDialog) taskCreateDialog.setAttribute("open", "open");
    }

    async function openConfigSettings() {
      const generation = ++configSettingsLoadGeneration;
      showConfigStatusMessage("");
      try {
        const response = await fetch("/api/settings/config");
        if (generation !== configSettingsLoadGeneration) return;
        if (!response.ok) {
          const message = await responseErrorMessage(response, "Unable to load project settings");
          if (generation !== configSettingsLoadGeneration) return;
          showConfigStatusMessage(message);
          return;
        }
        const payload = await response.json();
        if (generation !== configSettingsLoadGeneration) return;
        const settings = payload.settings || {};
        if (configSettingsForm) {
          configSettingsForm.elements.projectName.value = settings.projectName || "";
          configSettingsForm.elements.defaultAssignee.value = settings.defaultAssignee || "";
          configSettingsForm.elements.dateFormat.value = settings.dateFormat || "";
          configSettingsForm.elements.defaultPort.value = settings.defaultPort || "";
          configSettingsForm.elements.activeBranchDays.value = settings.activeBranchDays || "";
          configSettingsForm.elements.zeroPaddedIds.value = settings.zeroPaddedIds || "";
          configSettingsForm.elements.includeDatetimeInDates.checked = Boolean(settings.includeDatetimeInDates);
          configSettingsForm.elements.autoOpenBrowser.checked = Boolean(settings.autoOpenBrowser);
          configSettingsForm.elements.remoteOperations.checked = Boolean(settings.remoteOperations);
          configSettingsForm.elements.checkActiveBranches.checked = Boolean(settings.checkActiveBranches);
          configSettingsForm.elements.autoCommit.checked = Boolean(settings.autoCommit);
        }
        statusRows = Array.isArray(settings.statusRows)
          ? settings.statusRows.map((row) => ({name: String(row.name || ""), taskCount: Number(row.taskCount) || 0}))
          : [];
        statusKeyByName.clear();
        const statusKeys = Array.isArray(settings.statusKeys) ? settings.statusKeys : [];
        statusRows.forEach((row, index) => {
          if (typeof statusKeys[index] === "string") statusKeyByName.set(row.name, statusKeys[index]);
        });
        configDefaultStatus = String(settings.defaultStatus || "");
        configDefaultStatusKey = typeof settings.defaultStatusKey === "string"
          ? settings.defaultStatusKey
          : statusKey(configDefaultStatus);
        renderStatusRows();
        if (configSettingsDialog && !configSettingsDialog.open && configSettingsDialog.showModal) {
          configSettingsDialog.showModal();
        } else if (configSettingsDialog && !configSettingsDialog.open) {
          configSettingsDialog.setAttribute("open", "open");
        }
      } catch (error) {
        if (generation === configSettingsLoadGeneration) {
          showConfigStatusMessage(error instanceof Error ? error.message : "Unable to load project settings");
        }
      }
    }

    async function openDodDefaultsSettings() {
      const response = await fetch("/api/settings/dod-defaults");
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const payload = await response.json();
      if (dodDefaultsForm) {
        dodDefaultsForm.elements.items.value = (payload.items || []).join("\n");
      }
      if (dodDefaultsDialog && dodDefaultsDialog.showModal) dodDefaultsDialog.showModal();
      else if (dodDefaultsDialog) dodDefaultsDialog.setAttribute("open", "open");
    }

    async function refreshServiceStatus() {
      const response = await fetch("/api/service/status", {
        headers: {"Accept": "application/json"},
        cache: "no-store",
      });
      if (!response.ok) {
        console.error(await response.text());
        return false;
      }
      const status = await response.json();
      setText("service-status-project", status.projectName);
      setText("service-status-root", status.projectRoot);
      setText("service-status-backlog", status.backlogDir);
      setText("service-status-host", status.host);
      setText("service-status-port", String(status.port || ""));
      setText("service-status-url", status.rootUrl);
      if (serviceShutdownConfirm) serviceShutdownConfirm.disabled = Boolean(status.shutdownInProgress);
      if (status.shutdownInProgress) {
        const requestedAt = status.shutdownRequestedAt ? ` at ${status.shutdownRequestedAt}` : "";
        setText("service-status-message", `Shutdown has been requested${requestedAt}.`);
      } else {
        setText("service-status-message", status.shutdownSupported ? "Shutdown is available from this local browser session." : "");
      }
      return true;
    }

    function renderServiceRequestLog(requests) {
      const list = document.getElementById("service-request-log");
      if (!list) return;
      list.replaceChildren();
      if (!requests || requests.length === 0) {
        const empty = document.createElement("li");
        empty.textContent = "No requests recorded";
        list.appendChild(empty);
        return;
      }
      requests.slice(-10).reverse().forEach((request) => {
        const item = document.createElement("li");
        item.textContent = `${request.timestamp} ${request.method} ${request.path} ${request.status}`;
        list.appendChild(item);
      });
    }

    async function refreshServiceRequests() {
      const response = await fetch("/api/service/requests", {
        headers: {"Accept": "application/json"},
        cache: "no-store",
      });
      if (!response.ok) {
        console.error(await response.text());
        return false;
      }
      const payload = await response.json();
      renderServiceRequestLog(payload.requests || []);
      return true;
    }

    async function refreshServicePanel() {
      const loaded = await refreshServiceStatus();
      if (!loaded) return false;
      await refreshServiceRequests();
      return true;
    }

    async function openServiceStatus() {
      const loaded = await refreshServicePanel();
      if (!loaded) return;
      if (serviceStatusDialog && serviceStatusDialog.showModal) serviceStatusDialog.showModal();
      else if (serviceStatusDialog) serviceStatusDialog.setAttribute("open", "open");
    }

    async function submitServiceShutdown(event) {
      event.preventDefault();
      const response = await fetch("/api/service/shutdown", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      const payload = await response.json();
      if (serviceShutdownConfirm) serviceShutdownConfirm.disabled = Boolean(payload.shutdownInProgress);
      setText("service-status-message", payload.message || "Server is stopping.");
    }

    async function submitMilestoneCreate(event) {
      event.preventDefault();
      const form = event.currentTarget;
      const control = event.submitter;
      const data = new FormData(form);
      setMilestoneBusy(control, true);
      showMilestoneMessage("");
      try {
        const response = await fetch("/api/milestones", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            title: String(data.get("title") || ""),
            description: String(data.get("description") || ""),
            dueDate: String(data.get("dueDate") || ""),
          }),
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to create milestone"));
        }
        const created = (await response.json()).milestone;
        selectedMilestoneKey = created.selectionKey;
        form.reset();
        const completedAction = `Created ${created.title}`;
        if (await loadMilestones(completedAction)) showMilestoneMessage(`${completedAction}.`);
      } catch (error) {
        showMilestoneMessage(error instanceof Error ? error.message : "Unable to create milestone");
      } finally {
        setMilestoneBusy(control, false);
      }
    }

    async function submitMilestoneEdit(event) {
      event.preventDefault();
      const selected = selectedMilestone();
      if (!selected || selected.archived) return;
      const form = event.currentTarget;
      const control = event.submitter;
      const data = new FormData(form);
      const body = {
        title: String(data.get("title") || ""),
        description: String(data.get("description") || ""),
        ...(selected.format === "current"
          ? {dueDate: String(data.get("dueDate") || "")}
          : {}),
      };
      setMilestoneBusy(control, true);
      showMilestoneMessage("");
      try {
        const response = await fetch(`/api/milestones/${encodeURIComponent(selected.key)}/edit`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body),
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to update milestone"));
        }
        const updated = (await response.json()).milestone;
        selectedMilestoneKey = updated.selectionKey;
        const completedAction = `Saved ${updated.title}`;
        if (await loadMilestones(completedAction)) showMilestoneMessage(`${completedAction}.`);
      } catch (error) {
        showMilestoneMessage(error instanceof Error ? error.message : "Unable to update milestone");
      } finally {
        setMilestoneBusy(control, false);
      }
    }

    async function archiveSelectedMilestone() {
      const selected = selectedMilestone();
      const control = milestoneArchiveButton;
      if (!selected || selected.archived) return;
      setMilestoneBusy(control, true);
      showMilestoneMessage("");
      try {
        const response = await fetch(`/api/milestones/${encodeURIComponent(selected.key)}/archive`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({}),
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to archive milestone"));
        }
        const archived = (await response.json()).milestone;
        selectedMilestoneKey = archived.selectionKey;
        const completedAction = `Archived ${archived.title}`;
        if (await loadMilestones(completedAction)) showMilestoneMessage(`${completedAction}.`);
      } catch (error) {
        showMilestoneMessage(error instanceof Error ? error.message : "Unable to archive milestone");
      } finally {
        setMilestoneBusy(control, false);
      }
    }

    async function removeSelectedMilestone() {
      const selected = selectedMilestone();
      const control = milestoneRemoveButton;
      if (!selected || selected.archived || !milestoneEditForm) return;
      const policy = milestoneEditForm.querySelector('input[name="taskHandling"]:checked');
      if (selected.taskReferenceCount > 0 && !policy) {
        showMilestoneMessage("Choose whether to keep or clear task references before removing.");
        milestoneEditForm.querySelector('input[name="taskHandling"]')?.focus();
        return;
      }
      const body = selected.taskReferenceCount > 0 ? {taskHandling: policy.value} : {};
      setMilestoneBusy(control, true);
      showMilestoneMessage("");
      try {
        const response = await fetch(`/api/milestones/${encodeURIComponent(selected.key)}/remove`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify(body),
        });
        if (!response.ok) {
          throw new Error(await responseErrorMessage(response, "Unable to remove milestone"));
        }
        const removed = (await response.json()).milestone;
        selectedMilestoneKey = "";
        const completedAction = `Removed ${removed.title}`;
        if (await loadMilestones(completedAction)) showMilestoneMessage(`${completedAction}.`);
      } catch (error) {
        showMilestoneMessage(error instanceof Error ? error.message : "Unable to remove milestone");
      } finally {
        setMilestoneBusy(control, false);
      }
    }

    async function submitTaskCreate(event) {
      event.preventDefault();
      const form = event.currentTarget;
      syncAllRichEditors(taskCreateForm);
      const data = new FormData(form);
      const criteria = String(data.get("acceptanceCriteria") || "")
        .split("\n")
        .map((item) => item.trim())
        .filter(Boolean);
      const response = await fetch("/api/tasks", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
          title: String(data.get("title") || ""),
          status: String(data.get("status") || ""),
          priority: String(data.get("priority") || ""),
          milestone: String(data.get("milestone") || ""),
          assignees: metadataList(data.get("assignees")),
          labels: metadataList(data.get("labels")),
          description: String(data.get("description") || ""),
          acceptanceCriteria: criteria,
        }),
      });
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      window.location.reload();
    }

    async function submitTaskEdit(event) {
      event.preventDefault();
      const form = event.currentTarget;
      const taskId = form.dataset.taskId;
      if (!taskId) return;
      syncAllRichEditors(taskEditForm);
      const changes = {};
      for (const [name, value] of new FormData(form)) {
        if (value === taskEditBaseline.get(name)) continue;
        if (name === "assignees" || name === "labels") {
          changes[name] = metadataList(value);
        } else if (name === "acceptanceCriteria") {
          changes[name] = value.split("\n").map((item) => item.trim()).filter(Boolean);
        } else if (name === "priority" && !value.trim()) {
          changes.clearPriority = true;
        } else {
          changes[name] = value;
        }
      }
      if (!Object.keys(changes).length) {
        taskEditDialog?.close();
        return;
      }
      if (taskEditMessage) taskEditMessage.textContent = "";
      try {
        const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/edit`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({...changes, revision: form.dataset.revision}),
        });
        if (!response.ok) throw new Error(await responseErrorMessage(response, "Unable to save task"));
        window.location.reload();
      } catch (error) {
        if (taskEditMessage) taskEditMessage.textContent = error instanceof Error ? error.message : "Unable to save task";
      }
    }

    async function submitTaskChecklistState(event) {
      const checkbox = event.currentTarget;
      const taskId = taskDialog?.dataset.taskId;
      const section = checkbox?.dataset.checklistSection;
      const index = Number(checkbox?.dataset.checklistIndex);
      if (!taskId || !section || !Number.isInteger(index)) return;
      const revision = taskDialog.dataset.revision;
      setChecklistBusy(true);
      if (checklistMessage) checklistMessage.textContent = "";
      let payload;
      try {
        const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/checklist`, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({section, index, checked: checkbox.checked, revision}),
        });
        if (!response.ok) throw new Error(await responseErrorMessage(response, "Unable to update checklist"));
        payload = await response.json();
      } catch (error) {
        if (!taskDialog.contains(checkbox)) return;
        checkbox.checked = !checkbox.checked;
        setChecklistBusy(false);
        setText("task-dialog-checklist-message", error instanceof Error ? error.message : "Unable to update checklist");
        return;
      }
      if (!taskDialog.contains(checkbox)) return;
      taskDialog.dataset.revision = payload.task.revision;
      setText("task-dialog-updated", payload.task.updatedDate);
      renderChecklist(
        "task-dialog-acceptance",
        payload.task.acceptanceCriteria,
        "acceptanceCriteria",
        payload.task.mutable === true,
      );
      renderChecklist(
        "task-dialog-dod",
        payload.task.definitionOfDone,
        "definitionOfDone",
        payload.task.mutable === true,
      );
    }

    async function submitTaskArchive(event) {
      event.preventDefault();
      const taskId = taskArchiveConfirm?.dataset.taskId;
      if (!taskId) return;
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/archive`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({}),
      });
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      window.location.reload();
    }

    async function submitConfigSettings(event) {
      event.preventDefault();
      if (statusAddInFlight) {
        showConfigStatusMessage("Wait for the status name check to finish.");
        return;
      }
      const form = event.currentTarget;
      const data = new FormData(form);
      const control = event.submitter;
      if (control) control.disabled = true;
      showConfigStatusMessage("");
      try {
        const response = await fetch("/api/settings/config", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            settings: {
              projectName: String(data.get("projectName") || ""),
              defaultAssignee: String(data.get("defaultAssignee") || ""),
              defaultStatus: String(form.elements.defaultStatus.value || ""),
              dateFormat: String(data.get("dateFormat") || ""),
              defaultPort: Number(data.get("defaultPort") || 0),
              activeBranchDays: Number(data.get("activeBranchDays") || 0),
              zeroPaddedIds: String(data.get("zeroPaddedIds") || ""),
              statuses: statusRows.map((row) => row.name),
              includeDatetimeInDates: Boolean(form.elements.includeDatetimeInDates?.checked),
              autoOpenBrowser: Boolean(form.elements.autoOpenBrowser?.checked),
              remoteOperations: Boolean(form.elements.remoteOperations?.checked),
              checkActiveBranches: Boolean(form.elements.checkActiveBranches?.checked),
              autoCommit: Boolean(form.elements.autoCommit?.checked),
            },
          }),
        });
        if (!response.ok) {
          showConfigStatusMessage(await responseErrorMessage(response, "Unable to save project settings"));
          return;
        }
        window.location.reload();
      } catch (error) {
        showConfigStatusMessage(error instanceof Error ? error.message : "Unable to save project settings");
      } finally {
        if (control) control.disabled = false;
      }
    }

    async function submitDodDefaultsSettings(event) {
      event.preventDefault();
      const form = event.currentTarget;
      const data = new FormData(form);
      const items = String(data.get("items") || "")
        .split("\n")
        .map((item) => item.trim())
        .filter(Boolean);
      const response = await fetch("/api/settings/dod-defaults", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({items}),
      });
      if (!response.ok) {
        console.error(await response.text());
        return;
      }
      window.location.reload();
    }

    document.getElementById("milestones-open")?.addEventListener("click", openMilestones);
    milestoneCreateForm?.addEventListener("submit", submitMilestoneCreate);
    milestoneEditForm?.addEventListener("submit", submitMilestoneEdit);
    milestoneArchiveButton?.addEventListener("click", archiveSelectedMilestone);
    milestoneRemoveButton?.addEventListener("click", removeSelectedMilestone);
    document.getElementById("task-create-open")?.addEventListener("click", openTaskCreate);
    document.getElementById("task-create-cancel")?.addEventListener("click", () => taskCreateDialog?.close());
    taskCreateForm?.addEventListener("submit", submitTaskCreate);
    document.getElementById("task-edit-cancel")?.addEventListener("click", () => taskEditDialog?.close());
    taskEditForm?.addEventListener("submit", submitTaskEdit);
    document.getElementById("task-archive-cancel")?.addEventListener("click", () => taskArchiveDialog?.close());
    taskArchiveConfirm?.addEventListener("click", submitTaskArchive);
    document.getElementById("config-settings-open")?.addEventListener("click", openConfigSettings);
    document.getElementById("config-settings-cancel")?.addEventListener("click", () => configSettingsDialog?.close());
    configSettingsForm?.addEventListener("submit", submitConfigSettings);
    configSettingsForm?.elements.defaultStatus?.addEventListener("change", (event) => {
      configDefaultStatus = event.currentTarget.value;
      const row = statusRows.find((item) => item.name === configDefaultStatus);
      configDefaultStatusKey = row ? statusRowKey(row) : statusKey(configDefaultStatus);
      showConfigStatusMessage("");
      renderStatusRows();
    });
    configStatusAddButton?.addEventListener("click", addStatusFromInput);
    configStatusAddInput?.addEventListener("keydown", async (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      await addStatusFromInput();
    });
    document.getElementById("dod-defaults-open")?.addEventListener("click", openDodDefaultsSettings);
    document.getElementById("dod-defaults-cancel")?.addEventListener("click", () => dodDefaultsDialog?.close());
    dodDefaultsForm?.addEventListener("submit", submitDodDefaultsSettings);
    document.getElementById("documents-open")?.addEventListener("click", openDocuments);
    document.getElementById("decisions-open")?.addEventListener("click", openDecisions);
    document.getElementById("service-status-open")?.addEventListener("click", openServiceStatus);
    document.getElementById("service-status-refresh")?.addEventListener("click", refreshServicePanel);
    serviceShutdownConfirm?.addEventListener("click", submitServiceShutdown);
    document.querySelectorAll("[data-markdown-command]").forEach((button) => {
      button.addEventListener("click", () => {
        applyMarkdownFormat(toolbarTextarea(button), button.dataset.markdownCommand);
      });
    });
    document.querySelectorAll("button[data-markdown-mode]").forEach((button) => {
      button.addEventListener("click", () => {
        const target = button.dataset.markdownTarget || "";
        const textarea = document.getElementById(target);
        if (!(textarea instanceof HTMLTextAreaElement)) return;
        if (button.dataset.markdownMode === "preview") showMarkdownPreview(textarea);
        else if (button.dataset.markdownMode === "rich") showMarkdownRich(textarea);
        else showMarkdownEdit(textarea);
      });
    });
    document.querySelectorAll("[data-markdown-rich-for]").forEach((rich) => {
      rich.addEventListener("input", () => {
        const target = rich.dataset.markdownRichFor || "";
        const textarea = document.getElementById(target);
        if (textarea instanceof HTMLTextAreaElement) syncRichEditorToTextarea(textarea);
      });
    });

    document.querySelectorAll("[data-task-details]").forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        openTaskDetails(button.dataset.taskDetails);
      });
    });
    document.querySelectorAll("[data-task-edit]").forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        openTaskEdit(button.dataset.taskEdit);
      });
    });
    document.querySelectorAll("[data-task-archive]").forEach((button) => {
      button.addEventListener("click", (event) => {
        event.stopPropagation();
        openTaskArchive(button.dataset.taskArchive);
      });
    });
    document.querySelectorAll("[data-sort]").forEach((button) => {
      button.addEventListener("click", () => sortColumn(button));
    });

    document.querySelectorAll('[data-task-id][draggable="true"]').forEach((task) => {
      task.addEventListener("dragstart", (event) => {
        draggedTaskId = task.dataset.taskId;
        event.dataTransfer.setData("text/plain", draggedTaskId);
      });
    });
    document.querySelectorAll('[data-status][data-assignable="true"]').forEach((column) => {
      column.addEventListener("dragover", (event) => {
        event.preventDefault();
        column.classList.add("drag-over");
      });
      column.addEventListener("dragleave", () => column.classList.remove("drag-over"));
      column.addEventListener("drop", async (event) => {
        event.preventDefault();
        column.classList.remove("drag-over");
        const taskId = event.dataTransfer.getData("text/plain") || draggedTaskId;
        const status = column.dataset.status;
        if (!taskId || !status) return;
        showBoardMessage("");
        try {
          const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/status`, {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({status}),
          });
          if (!response.ok) {
            throw new Error(await responseErrorMessage(response, "Unable to move task"));
          }
          window.location.reload();
        } catch (error) {
          showBoardMessage(error instanceof Error ? error.message : "Unable to move task");
        }
      });
    });
    document.querySelectorAll("dialog").forEach((dialog) => {
      dialog.addEventListener("close", () => {
        if (pendingBoardRevision && !hasOpenDialog()) window.location.reload();
      });
    });
    if (!connectBoardRevisionEvents()) startBoardRevisionPolling();
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) pollBoardRevision();
    });
