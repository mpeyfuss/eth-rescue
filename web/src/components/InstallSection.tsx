import { useState } from "react";
import type { Mode } from "../App";
import { assistantPrompt, COMMANDS, detectOs, type Os, OS_GUIDES, RELEASE_PAGE, type Tool, UV_DOCS } from "../guide";
import { CommandLine, CopyButton } from "./Command";
import { BreakGlassCards } from "./Education";

interface Props {
  mode?: Mode;
  tool: Tool;
  setTool: (tool: Tool) => void;
  onContinue?: () => void;
}

export function InstallSection({ mode = "prepare", tool, setTool, onContinue }: Props) {
  const [os, setOs] = useState<Os>(() => detectOs(navigator.userAgent));
  const preparing = mode === "prepare";

  return (
    <section className="card">
      <h2>{preparing ? "Before an emergency" : "Before you start"}</h2>
      <p className="muted">
        {preparing
          ? "Most time lost during a compromise goes to finding a clean computer, installing tools, waiting on an exchange withdrawal for gas, or hunting down contract addresses under stress. Do them now so a rescue takes minutes instead of hours."
          : "This page only builds the plan. The rescue itself runs on your computer, in the ETH Rescue app or from the command line. Use a computer you trust: if malware stole the key, don't run the rescue on that machine."}
      </p>
      {preparing && <BreakGlassCards />}
      <h3>{preparing ? "Install ETH Rescue and fund a gas wallet" : "Install ETH Rescue on a clean computer"}</h3>
      <InstallSteps tool={tool} setTool={setTool} os={os} setOs={setOs} preparing={preparing} />
      {tool === "cli" && <AiAssistantCard os={os} />}
      {onContinue && (
        <div className="step-footer">
          <span className="muted">You can finish this later and enter addresses now.</span>
          <button type="button" className="primary" onClick={onContinue}>
            Next: Set up wallets →
          </button>
        </div>
      )}
    </section>
  );
}

const TOOLS: { value: Tool; title: string; desc: string }[] = [
  { value: "app", title: "Desktop app", desc: "Download and open it. No terminal needed." },
  { value: "cli", title: "Command line", desc: "For terminal users and older Linux systems." },
];

export function ToolPicker({ tool, setTool }: { tool: Tool; setTool: (tool: Tool) => void }) {
  return (
    <div className="tool-picker" role="group" aria-label="How to run the rescue">
      {TOOLS.map(({ value, title, desc }) => (
        <button key={value} type="button" aria-pressed={tool === value} onClick={() => setTool(value)}>
          <strong>{title}</strong>
          <span>{desc}</span>
        </button>
      ))}
    </div>
  );
}

interface StepsProps {
  os: Os;
  preparing: boolean;
}

export function InstallSteps({
  tool,
  setTool,
  os,
  setOs,
  preparing = false,
}: {
  tool: Tool;
  setTool: (tool: Tool) => void;
  os: Os;
  setOs: (os: Os) => void;
  preparing?: boolean;
}) {
  const Steps = tool === "app" ? AppSteps : CliSteps;
  return (
    <div>
      <ToolPicker tool={tool} setTool={setTool} />
      <div className="tabs" role="group" aria-label="Operating system">
        {(Object.keys(OS_GUIDES) as Os[]).map((value) => (
          <button key={value} type="button" aria-pressed={os === value} onClick={() => setOs(value)}>
            {OS_GUIDES[value].label}
          </button>
        ))}
      </div>
      <Steps os={os} preparing={preparing} />
    </div>
  );
}

function AppSteps({ os, preparing }: StepsProps) {
  const guide = OS_GUIDES[os];
  return (
    <ol className="steps compact-steps">
      <li>
        Download the app{preparing ? " (on your backup computer too, if you have one)" : ""}:
        <div className="buttons">
          {guide.downloads.map(({ label, url }) => (
            <a key={url} className="button primary" href={url}>
              {label}
            </a>
          ))}
        </div>
        <span className="muted">
          {guide.appNote}{" "}
          <a href={RELEASE_PAGE} target="_blank" rel="noreferrer">
            All files and checksums
          </a>
        </span>
      </li>
      <li>
        {guide.installApp}
        {guide.allowApp && <p className="muted">{guide.allowApp}</p>}
      </li>
      <li>
        {preparing ? (
          <>
            Click <strong>Create gas wallet</strong> and send the new wallet 0.02–0.05 ETH. Write down its private key,
            and enter its address in the Wallets step.
          </>
        ) : (
          <>
            No gas wallet yet? Click <strong>Create gas wallet</strong>. It shows the private key once, so save it.
          </>
        )}
      </li>
    </ol>
  );
}

function CliSteps({ os, preparing }: StepsProps) {
  const guide = OS_GUIDES[os];
  return (
    <ol className="steps compact-steps">
      <li>
        Open {guide.terminal}
        {preparing ? " (on your backup computer too, if you have one)" : ""}.
      </li>
      <li>
        Install <a href={UV_DOCS} target="_blank" rel="noreferrer">uv</a>, which runs ETH Rescue, then close and
        reopen the terminal:
        <CommandLine command={guide.installUv} />
      </li>
      <li>
        {preparing
          ? "Download eth-rescue now so it starts right away when you need it:"
          : "Check that eth-rescue runs. The first run downloads it:"}
        <CommandLine command={COMMANDS.check} />
      </li>
      <li>
        {preparing
          ? "Create a gas wallet and send it 0.02–0.05 ETH. Write down its private key, and enter its address in the Wallets step:"
          : "No gas wallet yet? Create one. It prints the private key once, so save it:"}
        <CommandLine command={COMMANDS.gasWallet} />
      </li>
    </ol>
  );
}

export function AiAssistantCard({ os }: { os: Os }) {
  const prompt = assistantPrompt(os);
  return (
    <div className="ai-helper-card">
      <div className="ai-helper-top">
        <div>
          <strong>New to the terminal?</strong>
          <p className="muted">
            Paste this prompt into Claude or ChatGPT. It walks you through one command at a time and tells the assistant
            never to ask for your keys or seed phrase.
          </p>
        </div>
        <CopyButton text={prompt} label="Copy prompt" />
      </div>
      <details>
        <summary>Show prompt ({OS_GUIDES[os].label})</summary>
        <pre className="preview prompt" aria-label="Assistant prompt">
          {prompt}
        </pre>
      </details>
    </div>
  );
}
