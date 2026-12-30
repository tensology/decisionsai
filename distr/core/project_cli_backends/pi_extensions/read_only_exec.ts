import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { resolve, sep } from "node:path";

const SAFE_COMMANDS = [
	/^node\s+(?:--check|--test|node_modules\/\.bin\/(?:tsc|eslint|vitest|jest))(?:\s+[A-Za-z0-9_./*?=@:+-]+)*$/,
	/^(?:python3?|pytest|\.venv\/bin\/(?:python3?|pytest|ruff|mypy|pyright)|(?:~|\/(?:Users|home)\/[A-Za-z0-9._-]+)\/\.virtualenvs\/[A-Za-z0-9._-]+\/bin\/(?:python3?|pytest|ruff|mypy|pyright))(?:\s+(?:-m\s+(?:pytest|unittest)\s+)?[A-Za-z0-9_./*?=@:+-]+)*$/,
	/^(?:npm|pnpm|yarn)\s+(?:test|run\s+(?:test|lint|typecheck|check))(?:\s+--?[A-Za-z0-9_.:=+-]+)*$/,
	/^npx\s+(?:eslint|tsc|vitest|jest)(?:\s+[A-Za-z0-9_./*?=@:+-]+)*$/,
	/^(?:ruff\s+check|mypy|pyright)(?:\s+[A-Za-z0-9_./*?=@:+-]+)*$/,
	/^git\s+(?:status|diff|log|show|branch|rev-parse)(?:\s+[A-Za-z0-9_./*?=@:%+-]+)*$/,
	/^date(?:\s+(?:--iso-8601|--rfc-3339|-u|--utc|\+[A-Za-z0-9_%:/-]+|"[A-Za-z0-9_%:+/ -]+"))*$/,
];

function inspectionTool(command: string): string | undefined {
	const [program, ...args] = command.replace(/^rtk(?: proxy)? /, "").split(" ");
	if (program === "ls") return "ls";
	if (program === "find" || (program === "rg" && args.includes("--files"))) return "find";
	if (program === "grep" || program === "rg") return "grep";
	if (program === "cat" || program === "head" || program === "tail") return "read";
	return undefined;
}

function isSafe(command: string): boolean {
	const normalized = command.trim().replace(/\s+/g, " ");
	if (!normalized || /[;&|><`$\\\n\r]/.test(normalized)) return false;
	if (/\b(?:--fix|--write|-w|install|add|remove|delete|clean|reset|checkout)\b/i.test(normalized)) return false;
	return SAFE_COMMANDS.some((pattern) => pattern.test(normalized));
}

export default function (pi: ExtensionAPI) {
	const projectRoot = resolve(process.cwd());
	pi.on("tool_call", async (event) => {
		if (!["read", "grep", "find", "ls"].includes(event.toolName)) return undefined;
		const input = event.input as Record<string, unknown>;
		const requested = String(input.path || ".");
		const target = resolve(projectRoot, requested);
		if (target !== projectRoot && !target.startsWith(`${projectRoot}${sep}`)) {
			return {
				block: true,
				reason: `Read-only workflow scope blocks paths outside the active project: ${requested}`,
			};
		}
		return undefined;
	});

	pi.registerTool({
		name: "exec",
		label: "Read-only verification",
		description: "Run an allowlisted non-mutating test, lint, type-check, git status, or git diff command in the project root.",
		promptSnippet: "Run a non-mutating verification command in the current project root",
		promptGuidelines: [
			"Inspect the project with read for file contents, grep for matches, find for file paths, and ls for directory listings.",
			"Use exec only for the exact non-mutating test, lint, type-check, git status, or git diff command needed as evidence.",
			"The exec tool already runs in the project root; never prefix a command with cd or shell operators.",
			"When the repository requires a project virtualenv, invoke its bin/python directly with -m pytest; do not activate a shell environment.",
		],
		parameters: Type.Object({
			command: Type.String({ description: "One allowlisted verification command, without cd or shell operators" }),
		}),
		async execute(_toolCallId, params, signal) {
			const command = String(params.command || "").trim().replace(/\s+/g, " ");
			if (!isSafe(command)) {
				const suggestedTool = inspectionTool(command);
				const nextStep = suggestedTool
					? `Use the ${suggestedTool} tool directly to inspect a path inside the active project.`
					: "Use read, grep, find, or ls for inspection. Use exec for an allowlisted verification command without cd or shell operators.";
				return {
					content: [{ type: "text", text: `Blocked: command is outside the read-only verification allowlist. ${nextStep}` }],
					details: { blocked: true, command, ...(suggestedTool ? { suggestedTool } : {}) },
				};
			}
			const result = await pi.exec("/bin/sh", ["-lc", command], {
				cwd: process.cwd(),
				signal,
				timeout: 120_000,
				maxBuffer: 2 * 1024 * 1024,
			});
			const combined = `${result.stdout || ""}${result.stderr || ""}`.slice(-80_000);
			return {
				content: [{ type: "text", text: `${combined}\nExit code: ${result.code}`.trim() }],
				details: { command, exitCode: result.code, killed: result.killed },
			};
		},
	});
}
