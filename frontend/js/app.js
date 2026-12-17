(() => {
  "use strict";

  const state = {
    conversationId: null,
    activeView: "chat",
    integrations: {
      google_oauth_configured: false,
      connected: false,
      user_email: null,
      services: { gmail: false, sheets: false, calendar: false },
    },
    autoRefresh: localStorage.getItem("workpilot_auto_refresh") !== "false",
    refreshTimerId: null,
  };

  const els = {
    sidebar: document.getElementById("sidebar"),
    backdrop: document.getElementById("sidebar-backdrop"),
    openSidebarBtn: document.getElementById("open-sidebar-btn"),
    closeSidebarBtn: document.getElementById("close-sidebar-btn"),
    newChatBtn: document.getElementById("new-chat-btn"),
    navItems: Array.from(document.querySelectorAll(".nav-item")),
    navGooglePill: document.getElementById("nav-google-pill"),
    conversationList: document.getElementById("conversation-list"),
    accountStatusDot: document.getElementById("account-status-dot"),
    accountEmail: document.getElementById("account-email"),
    sidebarAuthBtn: document.getElementById("sidebar-auth-btn"),
    viewTitle: document.getElementById("view-title"),
    viewSubtitle: document.getElementById("view-subtitle"),
    agentStatusDot: document.getElementById("agent-status-dot"),
    agentStatusText: document.getElementById("agent-status-text"),
    refreshAllBtn: document.getElementById("refresh-all-btn"),
    toastContainer: document.getElementById("toast-container"),
    viewChat: document.getElementById("view-chat"),
    viewIntegrations: document.getElementById("view-integrations"),
    viewSettings: document.getElementById("view-settings"),
    activeConvBadge: document.getElementById("active-conv-badge"),
    chatMessages: document.getElementById("chat-messages"),
    chatForm: document.getElementById("chat-form"),
    chatInput: document.getElementById("chat-input"),
    sendBtn: document.getElementById("send-btn"),
    approvalFilter: document.getElementById("approval-filter"),
    approvalList: document.getElementById("approval-list"),
    pendingCountBadge: document.getElementById("pending-count-badge"),
    activityFilter: document.getElementById("activity-filter"),
    activityList: document.getElementById("activity-list"),
    integrationAccountDesc: document.getElementById("integration-account-desc"),
    integrationConnectBtn: document.getElementById("integration-connect-btn"),
    integrationDisconnectBtn: document.getElementById("integration-disconnect-btn"),
    statusGmail: document.getElementById("status-gmail"),
    statusSheets: document.getElementById("status-sheets"),
    statusCalendar: document.getElementById("status-calendar"),
    recheckHealthBtn: document.getElementById("recheck-health-btn"),
    healthStatus: document.getElementById("health-status"),
    healthEnv: document.getElementById("health-env"),
    healthDb: document.getElementById("health-db"),
    healthGroq: document.getElementById("health-groq"),
    healthOAuth: document.getElementById("health-oauth"),
    healthTs: document.getElementById("health-ts"),
    autoRefreshToggle: document.getElementById("auto-refresh-toggle"),
  };

  function showToast(message, type = "info") {
    const toast = document.createElement("div");
    toast.className = `toast ${type}`;
    toast.textContent = message;
    els.toastContainer.appendChild(toast);
    setTimeout(() => {
      toast.remove();
    }, 4500);
  }

  function setAgentStatus(kind, label) {
    els.agentStatusDot.className = `pulse-dot ${kind}`;
    els.agentStatusText.textContent = label;
  }

  function formatTimestamp(isoStr) {
    if (!isoStr) return "—";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return isoStr;
    return dt.toLocaleString();
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });

    let data = null;
    const text = await resp.text();
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        data = { detail: text };
      }
    }

    if (!resp.ok) {
      const msg = (data && (data.detail || data.error)) || `Request failed (${resp.status})`;
      const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function toggleSidebar(open) {
    els.sidebar.classList.toggle("open", open);
    els.backdrop.classList.toggle("hidden", !open);
  }

  function switchView(viewName) {
    state.activeView = viewName;
    els.navItems.forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    els.viewChat.classList.toggle("hidden", viewName !== "chat");
    els.viewIntegrations.classList.toggle("hidden", viewName !== "integrations");
    els.viewSettings.classList.toggle("hidden", viewName !== "settings");

    const meta = {
      chat: ["Workspace Assistant", "Tool-using AI agent with human-in-the-loop security boundaries"],
      integrations: ["Workspace Integrations", "Manage Google OAuth 2.0 connection and service permissions"],
      settings: ["Settings & Health", "Backend readiness, database status, and dashboard preferences"],
    };
    els.viewTitle.textContent = meta[viewName][0];
    els.viewSubtitle.textContent = meta[viewName][1];
    toggleSidebar(false);

    if (viewName === "settings") {
      loadHealth();
    }
  }

  function renderWelcomeCard() {
    els.chatMessages.innerHTML = "";
    const card = document.createElement("div");
    card.className = "welcome-card";

    const h2 = document.createElement("h2");
    h2.textContent = "Direct your Google Workspace securely";
    const p = document.createElement("p");
    p.textContent =
      "WorkPilot executes read-only lookups and drafts immediately, and holds sensitive actions (sending emails, creating calendar events, updating cells) for your explicit approval.";

    const chips = document.createElement("div");
    chips.className = "prompt-chips";
    const presets = [
      ["List & summarize spreadsheets", "List my spreadsheets and summarize any pending tasks."],
      ["Summarize unread emails", "Search my unread emails from this week and summarize key action items."],
      ["Check calendar availability", "Check my calendar events for the next 3 days and identify open slots."],
    ];
    presets.forEach(([label, prompt]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn";
      btn.textContent = label;
      btn.addEventListener("click", () => {
        els.chatInput.value = prompt;
        els.chatInput.focus();
      });
      chips.appendChild(btn);
    });

    card.appendChild(h2);
    card.appendChild(p);
    card.appendChild(chips);
    els.chatMessages.appendChild(card);
  }

  function appendMessage(role, content, steps = []) {
    const welcome = els.chatMessages.querySelector(".welcome-card");
    if (welcome) welcome.remove();

    const row = document.createElement("div");
    row.className = `msg-row ${role}`;

    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";
    bubble.textContent = content;
    row.appendChild(bubble);

    if (Array.isArray(steps) && steps.length > 0) {
      const stepsDiv = document.createElement("div");
      stepsDiv.className = "steps-list";
      steps.forEach((step) => {
        const pill = document.createElement("span");
        const statusClass =
          step.status === "executed"
            ? "executed"
            : step.status === "approval_required"
              ? "approval_required"
              : "error";
        pill.className = `step-pill ${statusClass}`;
        pill.textContent = `${step.tool_name} • ${step.status}`;
        pill.title = step.summary || "";
        stepsDiv.appendChild(pill);
      });
      row.appendChild(stepsDiv);
    }

    els.chatMessages.appendChild(row);
    els.chatMessages.scrollTop = els.chatMessages.scrollHeight;
  }

  async function loadConversations() {
    try {
      const items = await apiFetch("/api/conversations", { method: "GET" });
      els.conversationList.innerHTML = "";
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "empty-muted";
        empty.textContent = "No conversations yet.";
        els.conversationList.appendChild(empty);
        return;
      }

      items.forEach((conv) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = `conv-item ${state.conversationId === conv.id ? "active" : ""}`;
        btn.textContent = conv.title || "Untitled conversation";
        btn.title = conv.title || conv.id;
        btn.addEventListener("click", () => openConversation(conv.id));
        els.conversationList.appendChild(btn);
      });
    } catch (err) {
      showToast(`Unable to load chat history: ${err.message}`, "error");
    }
  }

  async function openConversation(conversationId) {
    try {
      const detail = await apiFetch(`/api/conversations/${encodeURIComponent(conversationId)}`, {
        method: "GET",
      });
      state.conversationId = detail.id;
      els.activeConvBadge.textContent = detail.id.slice(0, 8);
      els.chatMessages.innerHTML = "";
      if (!detail.messages.length) {
        renderWelcomeCard();
      } else {
        detail.messages.forEach((msg) => appendMessage(msg.role, msg.content));
      }
      switchView("chat");
      loadConversations();
    } catch (err) {
      showToast(`Failed to open conversation: ${err.message}`, "error");
    }
  }

  function startNewConversation() {
    state.conversationId = null;
    els.activeConvBadge.textContent = "New session";
    renderWelcomeCard();
    switchView("chat");
    loadConversations();
  }

  function describeApprovalSummary(approval) {
    const args = approval.action_arguments || {};
    if (approval.action_type === "send_email") {
      const recipients = Array.isArray(args.to) ? args.to.join(", ") : "";
      return `Send email to ${recipients || "recipient"} — Subject: "${args.subject || ""}"`;
    }
    if (approval.action_type === "create_calendar_event") {
      return `Schedule "${args.summary || "Event"}" (${args.start_time || ""} → ${args.end_time || ""})`;
    }
    if (approval.action_type === "update_sheet_cell") {
      return `Update spreadsheet ${args.spreadsheet_id || ""} cell ${args.cell_range || ""} = "${args.value ?? ""}"`;
    }
    return `Execute sensitive action ${approval.action_type}`;
  }

  async function loadApprovals() {
    if (!state.integrations.connected) {
      els.pendingCountBadge.textContent = "0";
      els.approvalList.innerHTML = "";
      const notice = document.createElement("div");
      notice.className = "empty-muted";
      notice.textContent = "Connect your Google account to review and approve sensitive actions.";
      els.approvalList.appendChild(notice);
      return;
    }

    const filter = els.approvalFilter.value;
    const query = filter ? `?status=${encodeURIComponent(filter)}` : "";

    try {
      const approvals = await apiFetch(`/api/approvals${query}`, { method: "GET" });
      const pendingCount = approvals.filter((a) => a.status === "pending").length;
      if (filter === "pending") {
        els.pendingCountBadge.textContent = String(pendingCount);
      } else {
        els.pendingCountBadge.textContent = String(pendingCount);
      }

      els.approvalList.innerHTML = "";
      if (!approvals.length) {
        const empty = document.createElement("div");
        empty.className = "empty-muted";
        empty.textContent = filter === "pending" ? "No pending approvals." : "No approval requests found.";
        els.approvalList.appendChild(empty);
        return;
      }

      approvals.forEach((item) => {
        const card = document.createElement("div");
        card.className = "approval-card";

        const top = document.createElement("div");
        top.className = "card-top";
        const title = document.createElement("span");
        title.className = "action-title";
        title.textContent = item.action_type;
        const badge = document.createElement("span");
        badge.className = `status-pill ${item.status}`;
        badge.textContent = item.status;
        top.appendChild(title);
        top.appendChild(badge);

        const summary = document.createElement("div");
        summary.className = "detail-summary";
        summary.textContent = describeApprovalSummary(item);

        const pre = document.createElement("pre");
        pre.className = "payload-pre";
        pre.textContent = JSON.stringify(item.action_arguments, null, 2);

        const meta = document.createElement("div");
        meta.className = "meta-row";
        const hashSpan = document.createElement("span");
        hashSpan.textContent = `Hash: ${item.payload_hash.slice(0, 12)}…`;
        const expSpan = document.createElement("span");
        expSpan.textContent = `Expires: ${formatTimestamp(item.expires_at)}`;
        meta.appendChild(hashSpan);
        meta.appendChild(expSpan);

        card.appendChild(top);
        card.appendChild(summary);
        card.appendChild(pre);
        card.appendChild(meta);

        if (item.status === "pending") {
          const actions = document.createElement("div");
          actions.className = "card-actions";

          const approveBtn = document.createElement("button");
          approveBtn.type = "button";
          approveBtn.className = "btn btn-approve btn-sm";
          approveBtn.textContent = "Approve & Execute";
          approveBtn.addEventListener("click", () => handleApprove(item, approveBtn, rejectBtn));

          const rejectBtn = document.createElement("button");
          rejectBtn.type = "button";
          rejectBtn.className = "btn btn-danger btn-sm";
          rejectBtn.textContent = "Reject";
          rejectBtn.addEventListener("click", () => handleReject(item, approveBtn, rejectBtn));

          actions.appendChild(approveBtn);
          actions.appendChild(rejectBtn);
          card.appendChild(actions);
        }

        els.approvalList.appendChild(card);
      });
    } catch (err) {
      if (err.status === 401) {
        els.approvalList.innerHTML = '<div class="empty-muted">Sign in with Google to view approvals.</div>';
      } else {
        showToast(`Failed to load approvals: ${err.message}`, "error");
      }
    }
  }

  async function handleApprove(item, approveBtn, rejectBtn) {
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    approveBtn.textContent = "Executing...";
    try {
      const res = await apiFetch(`/api/approvals/${encodeURIComponent(item.id)}/approve`, {
        method: "POST",
        body: JSON.stringify({
          payload_hash: item.payload_hash,
          action_arguments: item.action_arguments,
        }),
      });
      if (res.executed) {
        showToast(`Approved and executed ${item.action_type}.`, "success");
        setAgentStatus("ready", "Ready");
      } else {
        showToast(
          `Approved ${item.action_type}, but execution reported an error.`,
          "error"
        );
      }
      await Promise.all([loadApprovals(), loadActivity()]);
    } catch (err) {
      showToast(`Approval failed: ${err.message}`, "error");
      await loadApprovals();
    }
  }

  async function handleReject(item, approveBtn, rejectBtn) {
    approveBtn.disabled = true;
    rejectBtn.disabled = true;
    rejectBtn.textContent = "Rejecting...";
    try {
      await apiFetch(`/api/approvals/${encodeURIComponent(item.id)}/reject`, {
        method: "POST",
        body: JSON.stringify({ reason: "Rejected from WorkPilot Approval Center" }),
      });
      showToast(`Rejected ${item.action_type} without execution.`, "info");
      setAgentStatus("ready", "Ready");
      await Promise.all([loadApprovals(), loadActivity()]);
    } catch (err) {
      showToast(`Rejection failed: ${err.message}`, "error");
      await loadApprovals();
    }
  }

  async function loadActivity() {
    if (!state.integrations.connected) {
      els.activityList.innerHTML = "";
      const empty = document.createElement("div");
      empty.className = "empty-muted";
      empty.textContent = "Connect Google Workspace to view audit logs.";
      els.activityList.appendChild(empty);
      return;
    }

    try {
      const logs = await apiFetch("/api/actions?limit=50", { method: "GET" });
      const selectedStatus = els.activityFilter.value;
      const filtered =
        selectedStatus === "all" ? logs : logs.filter((entry) => entry.status === selectedStatus);

      els.activityList.innerHTML = "";
      if (!filtered.length) {
        const empty = document.createElement("div");
        empty.className = "empty-muted";
        empty.textContent = "No matching activity records.";
        els.activityList.appendChild(empty);
        return;
      }

      filtered.forEach((entry) => {
        const card = document.createElement("div");
        card.className = "activity-card";

        const top = document.createElement("div");
        top.className = "card-top";
        const title = document.createElement("span");
        title.className = "action-title";
        title.textContent = entry.action_type;
        const badge = document.createElement("span");
        badge.className = `status-pill ${entry.status}`;
        badge.textContent = entry.status;
        top.appendChild(title);
        top.appendChild(badge);

        const meta = document.createElement("div");
        meta.className = "meta-row";
        const timeSpan = document.createElement("span");
        timeSpan.textContent = formatTimestamp(entry.created_at);
        meta.appendChild(timeSpan);

        const pre = document.createElement("pre");
        pre.className = "payload-pre";
        pre.textContent = JSON.stringify(entry.result || entry.arguments, null, 2);

        card.appendChild(top);
        card.appendChild(meta);
        card.appendChild(pre);
        els.activityList.appendChild(card);
      });
    } catch (err) {
      if (err.status !== 401) {
        showToast(`Failed to load activity history: ${err.message}`, "error");
      }
    }
  }

  function updateIntegrationUI(data) {
    state.integrations = data;
    const connected = Boolean(data.connected);

    els.accountStatusDot.className = `status-dot ${connected ? "online" : "offline"}`;
    els.accountEmail.textContent = connected ? data.user_email : "Not connected";
    els.navGooglePill.textContent = connected ? "Online" : "Offline";
    els.navGooglePill.className = `mini-pill ${connected ? "online" : "offline"}`;
    els.sidebarAuthBtn.textContent = connected ? "Disconnect Google" : "Connect Google";

    if (connected) {
      els.integrationAccountDesc.textContent = `Connected as ${data.user_email}.`;
      els.integrationConnectBtn.classList.add("hidden");
      els.integrationDisconnectBtn.classList.remove("hidden");
    } else {
      els.integrationAccountDesc.textContent = data.google_oauth_configured
        ? "Connect your Google account with least-privilege scopes to enable Gmail, Sheets, and Calendar tools."
        : "Google OAuth client credentials are not yet configured on the backend server.";
      els.integrationConnectBtn.classList.remove("hidden");
      els.integrationDisconnectBtn.classList.add("hidden");
    }

    const updatePill = (el, ok) => {
      el.textContent = ok ? "Connected" : "Disconnected";
      el.className = `status-pill ${ok ? "online" : "offline"}`;
    };
    updatePill(els.statusGmail, Boolean(data.services && data.services.gmail));
    updatePill(els.statusSheets, Boolean(data.services && data.services.sheets));
    updatePill(els.statusCalendar, Boolean(data.services && data.services.calendar));
  }

  async function loadIntegrationsStatus() {
    try {
      const data = await apiFetch("/api/integrations/status", { method: "GET" });
      updateIntegrationUI(data);
    } catch (err) {
      showToast(`Failed to check integration status: ${err.message}`, "error");
    }
  }

  async function loadHealth() {
    try {
      const data = await apiFetch("/api/health", { method: "GET" });
      els.healthStatus.textContent = data.status;
      els.healthEnv.textContent = data.environment;
      els.healthDb.textContent = data.database;
      els.healthGroq.textContent = data.groq_configured ? "Configured" : "Not configured";
      els.healthOAuth.textContent = data.google_oauth_configured ? "Configured" : "Not configured";
      els.healthTs.textContent = formatTimestamp(data.timestamp);
    } catch (err) {
      showToast(`Health check failed: ${err.message}`, "error");
    }
  }

  function startGoogleAuth() {
    if (!state.integrations.google_oauth_configured) {
      showToast("Google OAuth is not configured on the backend server.", "error");
      switchView("integrations");
      return;
    }
    window.location.href = "/auth/google";
  }

  async function disconnectGoogleAuth() {
    try {
      await apiFetch("/auth/logout", { method: "POST" });
      showToast("Disconnected Google Workspace.", "info");
      await refreshAll();
    } catch (err) {
      showToast(`Logout failed: ${err.message}`, "error");
    }
  }

  async function handleChatSubmit(event) {
    event.preventDefault();
    const message = els.chatInput.value.trim();
    if (!message) return;

    els.chatInput.value = "";
    els.sendBtn.disabled = true;
    setAgentStatus("busy", "Thinking & running tools...");
    appendMessage("user", message);

    try {
      const payload = { message };
      if (state.conversationId) {
        payload.conversation_id = state.conversationId;
      }
      const res = await apiFetch("/api/chat", {
        method: "POST",
        body: JSON.stringify(payload),
      });

      state.conversationId = res.conversation_id;
      els.activeConvBadge.textContent = res.conversation_id.slice(0, 8);
      appendMessage("assistant", res.reply, res.steps || []);

      if (res.status === "awaiting_approval") {
        setAgentStatus("waiting", "Awaiting Approval");
        showToast("Sensitive action queued in Approval Center.", "info");
      } else {
        setAgentStatus("ready", "Ready");
      }

      await Promise.all([loadConversations(), loadApprovals(), loadActivity()]);
    } catch (err) {
      setAgentStatus("error", "Error");
      appendMessage("assistant", `Error: ${err.message}`);
      showToast(err.message, "error");
    } finally {
      els.sendBtn.disabled = false;
      els.chatInput.focus();
    }
  }

  async function refreshAll() {
    await loadIntegrationsStatus();
    await Promise.all([loadConversations(), loadApprovals(), loadActivity()]);
    if (state.activeView === "settings") {
      await loadHealth();
    }
  }

  function setupAutoRefresh() {
    if (state.refreshTimerId) {
      clearInterval(state.refreshTimerId);
      state.refreshTimerId = null;
    }
    if (state.autoRefresh) {
      state.refreshTimerId = setInterval(() => {
        if (state.integrations.connected) {
          loadApprovals();
          loadActivity();
        }
      }, 15000);
    }
  }

  function bindEvents() {
    els.openSidebarBtn.addEventListener("click", () => toggleSidebar(true));
    els.closeSidebarBtn.addEventListener("click", () => toggleSidebar(false));
    els.backdrop.addEventListener("click", () => toggleSidebar(false));
    els.newChatBtn.addEventListener("click", startNewConversation);
    els.refreshAllBtn.addEventListener("click", refreshAll);

    els.navItems.forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    els.sidebarAuthBtn.addEventListener("click", () => {
      if (state.integrations.connected) {
        disconnectGoogleAuth();
      } else {
        startGoogleAuth();
      }
    });
    els.integrationConnectBtn.addEventListener("click", startGoogleAuth);
    els.integrationDisconnectBtn.addEventListener("click", disconnectGoogleAuth);

    els.approvalFilter.addEventListener("change", loadApprovals);
    els.activityFilter.addEventListener("change", loadActivity);
    els.recheckHealthBtn.addEventListener("click", loadHealth);

    els.autoRefreshToggle.checked = state.autoRefresh;
    els.autoRefreshToggle.addEventListener("change", (e) => {
      state.autoRefresh = e.target.checked;
      localStorage.setItem("workpilot_auto_refresh", String(state.autoRefresh));
      setupAutoRefresh();
    });

    els.chatForm.addEventListener("submit", handleChatSubmit);
    els.chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        els.chatForm.requestSubmit();
      }
    });

    document.querySelectorAll(".chip-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        els.chatInput.value = btn.dataset.prompt || "";
        els.chatInput.focus();
      });
    });
  }

  async function init() {
    bindEvents();
    const params = new URLSearchParams(window.location.search);
    if (params.get("auth") === "connected") {
      showToast("Google Workspace connected successfully.", "success");
      window.history.replaceState({}, document.title, "/");
    }
    await refreshAll();
    setupAutoRefresh();
  }

  init();
})();
