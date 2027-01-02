"use strict";

const POLL_MS = 300;
const EXPLORER = "https://etherscan.io";
const SUBMIT_LABELS = { flashbots: "Flashbots bundle (default)", mevblocker: "MEV Blocker" };
const STATUS_LABELS = { not_executed: "not executed" };
// By exit code; see ExitCode in engine.py.
const RESULTS = {
  simulate: {
    0: ["ok", "Simulation passed", "Nothing was sent. You can start the rescue when you are ready."],
  },
  run: {
    0: ["ok", "Rescue complete", "Check the results below. Confirm any unverified action yourself."],
  },
  any: {
    1: ["bad", "Could not run", "Nothing was sent. The activity below says what to fix."],
    2: ["bad", "Simulation failed", "Nothing was sent. The activity below says why."],
    3: ["bad", "The gas wallet needs more ETH", "It was not funded in time. See the activity below."],
    4: ["warn", "Could not confirm the rescue landed", "Check the gas wallet on a block explorer before you run it again."],
    5: ["bad", "Some actions were not rescued", "The rescue landed, but see the results below."],
    6: ["warn", "Not sent", "You chose not to send the rescue."],
    130: ["warn", "Stopped", "The activity below says whether anything was already sent."],
  },
};

const $ = (id) => document.getElementById(id);
let api;
let plan;
let run;

// Labels and network errors are untrusted, so text is only ever set as text.
function el(tag, { className, text, ...props } = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  node.append(...children);
  return node;
}

function show(view) {
  for (const id of ["load-view", "plan-view", "run-view"]) $(id).hidden = id !== view;
  window.scrollTo(0, 0);
}

function copy(source, button) {
  const range = document.createRange();
  range.selectNodeContents(source);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
  const label = button.dataset.label ?? (button.dataset.label = button.textContent);
  button.textContent = document.execCommand("copy") ? "Copied" : "Press Cmd/Ctrl+C";
  setTimeout(() => (button.textContent = label), 1500);
}

const explorerLink = (path, text) =>
  el("a", { href: `${EXPLORER}/${path}`, target: "_blank", rel: "noreferrer", text });

// --- Plan -------------------------------------------------------------------

async function openPlan(file) {
  if (!file) return;
  const reply = await api.load_plan(await file.text());
  $("load-error").hidden = !reply.error;
  if (reply.error) {
    $("load-error").textContent = `This plan can't be used:\n${reply.error}`;
    return;
  }
  plan = reply.plan;
  renderPlan();
  resetKeys();
  show("plan-view");
}

function renderPlan() {
  const rows = [
    ["Network", plan.network],
    ["Compromised", plan.compromised],
    ["Destination", plan.destination],
    ["Gas wallet", plan.gas_wallet ?? "Set by the key you enter"],
    ["Extra priority fee", `${plan.priority_fee_gwei} gwei`],
    ["Retry failed actions", plan.legacy_fallback ? "On" : "Off"],
  ];
  $("wallets").replaceChildren(...rows.flatMap(([name, value]) => [el("dt", { text: name }), el("dd", { text: value })]));
  $("fee-warning").hidden = !plan.high_priority_fee;
  $("fee-warning").textContent = "The priority fee is unusually high and is paid on every gas unit. Check it for a typo.";
  $("actions").replaceChildren(
    ...plan.actions.map((action, index) => {
      const item = el("li", {}, el("strong", { text: `${index + 1}. ${action.title}` }));
      item.append(el("span", { className: "muted", text: `${action.contract} · ${action.call}` }));
      if (action.custom) {
        item.append(el("span", { className: "custom", text: "Custom call: its arguments decide where anything goes." }));
      }
      return item;
    }),
  );

  const bundleOnly = plan.legacy_fallback;
  for (const option of $("submit-via").options) option.disabled = bundleOnly && option.value !== "flashbots";
  $("submit-via").value = "flashbots";
  $("submit-note").textContent = bundleOnly
    ? 'To use MEV Blocker, turn off "Retry failed actions" in the plan builder\'s settings and open the new plan.'
    : "Try MEV Blocker only if the rescue simulates cleanly but never lands.";
}

// --- Keys -------------------------------------------------------------------

function clearKeyInputs() {
  $("compromised-key").value = "";
  $("gas-key").value = "";
}

function resetKeys() {
  clearKeyInputs();
  $("compromised-error").textContent = "";
  $("gas-error").textContent = "";
  $("start-error").textContent = "";
  $("keys-form").hidden = false;
  $("start-card").hidden = true;
}

async function enterKeys(event) {
  event.preventDefault();
  const reply = await api.enter_keys($("compromised-key").value, $("gas-key").value);
  const errors = reply.errors ?? (reply.error ? { gas: reply.error } : {});
  $("compromised-error").textContent = errors.compromised ?? "";
  $("gas-error").textContent = errors.gas ?? "";
  if (Object.keys(errors).length) return;
  clearKeyInputs();
  $("gas-address").textContent = reply.gas_wallet;
  $("keys-form").hidden = true;
  $("start-card").hidden = false;
}

// --- Run --------------------------------------------------------------------

function headline(text, detail = "") {
  $("headline").textContent = text;
  $("detail").textContent = detail;
}

function log(level, ...content) {
  const list = $("log");
  const following = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.append(el("li", { className: `level-${level}` }, ...content));
  if (following) list.scrollTop = list.scrollHeight;
}

async function start(command) {
  const reply = await api.start(command, $("rpc").value, $("submit-via").value);
  $("start-error").textContent = reply.error ?? "";
  if (reply.error) return;
  run = { command, cursor: 0, approved: false, funded: null };
  $("log").replaceChildren();
  $("save-note").textContent = "";
  $("status").className = "card status";
  for (const id of ["funding", "confirm", "outcomes", "back", "save-log"]) $(id).hidden = true;
  $("spinner").hidden = $("stop").hidden = false;
  $("stop").disabled = false;
  headline("Connecting…");
  show("run-view");
  poll();
}

const handlers = {
  message: ({ level, text }) => log(level, text),
  phase: ({ title }) => {
    run.funded = null;
    log("phase", title);
  },
  bundle: ({ target_block, max_fee_per_gas }) => {
    run.maxFeeGwei = (Number(max_fee_per_gas) / 1e9).toFixed(2);
    headline("Testing the rescue…", `Prepared for block ${target_block}.`);
  },
  funding: (event) => {
    run.required = event.required;
    $("funding").hidden = event.funded;
    if (event.funded) {
      if (run.funded !== true) log("success", `Gas wallet funded (${event.balance}).`);
    } else {
      headline("Waiting for the gas wallet", "This continues by itself once the ETH arrives.");
      $("missing").textContent = event.missing;
      $("funding-address").textContent = event.address;
      $("funding-detail").textContent = `It holds ${event.balance} of the ${event.required} needed.`;
      if (run.funded !== false) log("warning", `The gas wallet needs at least ${event.missing} more.`);
    }
    run.funded = event.funded;
  },
  simulation: ({ ok, target_block }) => {
    if (ok) log("success", `Simulation for block ${target_block} passed.`);
  },
  submitting: ({ first_block, last_block }) => {
    headline("Sending the rescue…", `Watching blocks ${first_block} to ${last_block}. Keep this app open.`);
    log("info", `Sending for blocks ${first_block} to ${last_block}.`);
  },
  included: ({ block, transactions, statuses }) => {
    headline("The rescue landed", "Checking what arrived…");
    log("success", `Included in block ${block}.`);
    transactions.forEach((hash, index) => {
      log("info", explorerLink(`tx/${hash}`, hash), statuses[index] === 1 ? "" : " (reverted)");
    });
  },
  outcomes: ({ outcomes, interim }) => {
    if (interim) return;
    $("outcomes").hidden = false;
    $("outcome-list").replaceChildren(
      ...outcomes.map(({ index, status, detail, description }) => {
        const label = el("strong", { className: `status-${status}`, text: STATUS_LABELS[status] ?? status });
        const title = `${index + 1}. ${description ?? plan.actions[index].title} — `;
        const item = el("li", {}, title, label);
        if (detail) item.append(el("span", { className: "muted", text: detail }));
        return item;
      }),
    );
  },
  final_state: ({ compromised_balance, compromised_delegation }) => {
    log("info", `ETH left in the compromised wallet: ${compromised_balance}`);
    if (compromised_delegation) log("warning", `The compromised wallet is delegated to ${compromised_delegation}.`);
  },
};

async function poll() {
  const state = await api.poll(run.cursor);
  run.cursor += state.events.length;
  for (const event of state.events) handlers[event.event]?.(event);

  const asking = state.awaiting_answer && !state.stopping;
  if (asking && $("confirm").hidden) askToSend();
  $("confirm").hidden = !asking;
  if (state.stopping) {
    $("stop").disabled = true;
    headline("Stopping…", "Waiting for the current network request to finish.");
  }
  if (state.close_requested) askToQuit();
  if (state.code === null) setTimeout(poll, POLL_MS);
  else finish(state.code);
}

function askToSend() {
  headline("Waiting for your confirmation");
  $("confirm-destination").textContent = plan.destination;
  const retries = plan.legacy_fallback
    ? " Actions that fail are then retried as direct transactions without asking again."
    : "";
  $("confirm-note").textContent = `${plan.actions.length} action(s), plus any ETH left in the compromised wallet.${retries}`;
  $("confirm-fees").textContent =
    `Gas: up to ${run.required} at current fees (at most ${run.maxFeeGwei} gwei per gas unit).` +
    (plan.legacy_fallback ? " Retries cost extra." : "");
  const custom = plan.actions.flatMap((action, index) => (action.custom ? [`#${index + 1}`] : []));
  $("confirm-custom").hidden = !custom.length;
  $("confirm-custom").textContent = `Custom calls (${custom.join(", ")}) go wherever their own arguments say. Check them in the plan.`;
  $("send").disabled = $("decline").disabled = false;
}

function answer(send) {
  $("send").disabled = $("decline").disabled = true;
  run.approved ||= send;
  if (send) headline("Preparing to send…");
  api.answer(send);
}

function askToQuit() {
  // The rescue goes on behind this dialog, so after approval it may be sent at any moment.
  $("quit-note").textContent = run.approved
    ? "The rescue may already have been sent, and could still land. If you quit, you won't see the result, and failed actions won't be retried. Check the gas wallet on a block explorer before you run it again."
    : "Nothing has been sent yet.";
  if (!$("quit-dialog").open) $("quit-dialog").showModal();
}

function finish(code) {
  const [tone, title, detail] = RESULTS[run.command][code] ?? RESULTS.any[code];
  $("status").className = `card status ${tone}`;
  headline(title, detail);
  for (const id of ["spinner", "stop", "funding", "confirm"]) $(id).hidden = true;
  $("back").hidden = $("save-log").hidden = false;
  if ($("quit-dialog").open) $("quit-dialog").close();
}

async function saveLog() {
  const { saved, error } = await api.save_debug_log();
  if (saved) {
    $("save-note").textContent =
      `Saved to ${saved}. It has no private keys or signed transactions, but it shows your plan and wallet addresses, so share it privately.`;
  } else if (error) {
    $("save-note").textContent = error;
  }
}

// --- Updates ----------------------------------------------------------------

async function checkUpdate() {
  const { version, required, blocker, error } = await api.check_update();
  if (error) $("version").title = error;
  if (!version) return;
  $("update").hidden = false;
  $("update").classList.toggle("attention", required);
  $("update-title").textContent = `Version ${version} is available`;
  $("update-detail").textContent = [
    required ? "Your version is no longer safe to use. Update before you run a rescue." : "",
    blocker ?? "The app restarts, so you will need to open your plan again.",
  ].join(" ").trim();
  $("install-update").hidden = Boolean(blocker);
  $("download-update").hidden = !blocker;
}

async function installUpdate() {
  $("install-update").disabled = true;
  const progress = setInterval(async () => {
    const done = await api.update_progress();
    if ($("install-update").disabled) {
      $("update-detail").textContent = done < 1 ? `Downloading… ${Math.floor(done * 100)}%` : "Installing…";
    }
  }, 500);
  const { error } = await api.install_update();
  clearInterval(progress);
  if (!error) return;
  $("install-update").disabled = false;
  $("update-detail").textContent = error;
  $("download-update").hidden = false;
}

// --- Gas wallet -------------------------------------------------------------

async function newWallet() {
  const { address, key } = await api.new_gas_wallet();
  $("wallet-address").textContent = address;
  $("wallet-key").textContent = key;
  $("wallet-dialog").showModal();
}

function forgetWallet() {
  $("wallet-key").textContent = "";
  $("wallet-address").textContent = "";
}

// --- Wiring -----------------------------------------------------------------

function on(id, event, handler) {
  $(id).addEventListener(event, handler);
}

function wire() {
  on("choose", "click", () => $("file").click());
  on("file", "change", () => {
    openPlan($("file").files[0]);
    $("file").value = "";
  });
  // A file dropped outside the box must not replace the page.
  for (const name of ["dragover", "drop"]) document.addEventListener(name, (event) => event.preventDefault());
  on("drop", "dragover", () => $("drop").classList.add("over"));
  on("drop", "dragleave", () => $("drop").classList.remove("over"));
  on("drop", "drop", (event) => {
    $("drop").classList.remove("over");
    openPlan(event.dataTransfer.files[0]);
  });

  on("change-plan", "click", async () => {
    await api.forget_keys();
    resetKeys();
    show("load-view");
  });
  on("keys-form", "submit", enterKeys);
  on("forget-keys", "click", async () => {
    await api.forget_keys();
    resetKeys();
  });
  on("simulate", "click", () => start("simulate"));
  on("run", "click", () => start("run"));

  on("send", "click", () => answer(true));
  on("decline", "click", () => answer(false));
  on("stop", "click", () => api.stop());
  on("back", "click", () => show("plan-view"));
  on("save-log", "click", saveLog);
  on("copy-funding", "click", () => copy($("funding-address"), $("copy-funding")));

  on("install-update", "click", installUpdate);
  on("new-wallet", "click", newWallet);
  on("copy-wallet-address", "click", () => copy($("wallet-address"), $("copy-wallet-address")));
  on("copy-wallet-key", "click", () => copy($("wallet-key"), $("copy-wallet-key")));
  on("close-wallet", "click", () => $("wallet-dialog").close());
  on("wallet-dialog", "cancel", (event) => event.preventDefault());
  on("wallet-dialog", "close", forgetWallet);

  on("keep-running", "click", () => $("quit-dialog").close());
  on("quit", "click", () => {
    $("quit").disabled = $("keep-running").disabled = true;
    api.quit();
  });
}

window.addEventListener("pywebviewready", async () => {
  api = window.pywebview.api;
  wire();
  const { version, submit_via } = await api.info();
  $("version").textContent = `v${version}`;
  $("submit-via").replaceChildren(
    ...submit_via.map((value) => el("option", { value, text: SUBMIT_LABELS[value] ?? value })),
  );
  checkUpdate();
});
