"""Controlled Pi tool extension supplying Codex-compatible ``apply_patch``.

Kept strictly separate from ``pi_observation`` so the observational extension
retains its pure no-tool invariant. Only staged as a readonly (0o400) source
on writable workspaces, never registers commands, providers, subagents, or
network/subprocess calls, and enforces workspace-scoped dry-run validation
before modifying any file.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re


def extension_path(observation_extension):
    """Derive the deterministic readonly sibling path from the observer nonce."""
    observer = Path(observation_extension)
    match = re.fullmatch(r'\.scid-pi-observation-([0-9a-f]{64})\.ts', observer.name)
    if match is None:
        raise ValueError('pi_tools_observer_path_invalid')
    return str(observer.with_name('.scid-pi-tools-' + match.group(1) + '.ts'))


def extension_source():
    """Pure deterministic TypeScript extension registering only apply_patch."""
    return r'''// Controlled framework tool extension: workspace-scoped apply_patch only.
// No commands, providers, prompts, subprocesses, or network activity.
import fs from "node:fs";
import path from "node:path";
import { Type } from "typebox";

const PATCH_SCHEMA = Type.Object({
  patch: Type.String({
    description:
      "Patch text in Codex apply_patch format (*** Begin Patch ... *** End Patch) " +
      "supporting *** Add File:, *** Update File: (with optional *** Move to: and @@ hunks), " +
      "and *** Delete File: across one or more workspace-relative files.",
  }),
});

function resolveInside(rootReal, cwd, rawPath) {
  if (typeof rawPath !== "string" || !rawPath.trim() || rawPath.includes("\0")) {
    throw new Error(`Invalid patch path: ${JSON.stringify(rawPath)}`);
  }
  const candidate = path.resolve(cwd, rawPath.trim());
  const rel = path.relative(rootReal, candidate);
  if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
    throw new Error(`Patch path escapes workspace: ${rawPath}`);
  }
  // Walk existing ancestors to ensure no symlink redirects outside workspace.
  let probe = rootReal;
  for (const part of rel.split(path.sep)) {
    probe = path.join(probe, part);
    try {
      const st = fs.lstatSync(probe);
      if (probe === candidate && st.isDirectory()) {
        throw new Error(`Patch target is a directory: ${rawPath}`);
      }
      if (st.isSymbolicLink()) {
        const target = fs.realpathSync(probe);
        const trel = path.relative(rootReal, target);
        if (trel.startsWith("..") || path.isAbsolute(trel)) {
          throw new Error(`Symlink escapes workspace: ${rawPath}`);
        }
      }
    } catch (err) {
      if (err && err.code === "ENOENT") break;
      throw err;
    }
  }
  return candidate;
}

function parsePatch(text) {
  const normalized = text.replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  while (lines.length && lines[lines.length - 1] === "") lines.pop();
  if (!lines.length || lines[0].trim() !== "*** Begin Patch") {
    throw new Error("Patch must start with '*** Begin Patch'");
  }
  if (lines[lines.length - 1].trim() !== "*** End Patch") {
    throw new Error("Patch must end with '*** End Patch'");
  }
  const ops = [];
  let i = 1;
  const end = lines.length - 1;
  while (i < end) {
    const line = lines[i];
    if (line.startsWith("*** Add File: ")) {
      const target = line.slice("*** Add File: ".length).trim();
      i += 1;
      const added = [];
      while (i < end && !lines[i].startsWith("*** ")) {
        if (!lines[i].startsWith("+")) {
          throw new Error(`Add File '${target}' line ${i + 1} must start with '+'`);
        }
        added.push(lines[i].slice(1));
        i += 1;
      }
      ops.push({ kind: "add", path: target, lines: added });
    } else if (line.startsWith("*** Delete File: ")) {
      const target = line.slice("*** Delete File: ".length).trim();
      i += 1;
      ops.push({ kind: "delete", path: target });
    } else if (line.startsWith("*** Update File: ")) {
      const target = line.slice("*** Update File: ".length).trim();
      i += 1;
      let moveTo = null;
      if (i < end && lines[i].startsWith("*** Move to: ")) {
        moveTo = lines[i].slice("*** Move to: ".length).trim();
        i += 1;
      }
      const chunks = [];
      while (i < end && !lines[i].startsWith("*** ")) {
        if (!lines[i].startsWith("@@")) {
          throw new Error(`Update File '${target}' expected '@@' hunk header at line ${i + 1}`);
        }
        const header = lines[i].slice(2).trim();
        i += 1;
        const oldLines = [];
        const newLines = [];
        let eof = false;
        while (i < end && !lines[i].startsWith("@@") && !lines[i].startsWith("*** ")) {
          const hline = lines[i];
          if (hline.startsWith("+")) {
            newLines.push(hline.slice(1));
          } else if (hline.startsWith("-")) {
            oldLines.push(hline.slice(1));
          } else if (hline.startsWith(" ")) {
            oldLines.push(hline.slice(1));
            newLines.push(hline.slice(1));
          } else if (hline === "") {
            oldLines.push("");
            newLines.push("");
          } else {
            throw new Error(`Invalid hunk line in '${target}' at line ${i + 1}: ${hline}`);
          }
          i += 1;
        }
        if (i < end && lines[i].trim() === "*** End of File") {
          eof = true;
          i += 1;
        }
        chunks.push({ header, oldLines, newLines, eof });
      }
      if (!chunks.length && moveTo === null) {
        throw new Error(`Update File '${target}' contains no hunks`);
      }
      ops.push({ kind: "update", path: target, moveTo, chunks });
    } else if (line.trim() === "") {
      i += 1;
    } else {
      throw new Error(`Unexpected patch directive at line ${i + 1}: ${line}`);
    }
  }
  if (!ops.length) {
    throw new Error("Patch contains no file operations");
  }
  return ops;
}

function findSequence(haystack, needle, startIndex, eof) {
  if (!needle.length) return eof ? haystack.length : Math.min(startIndex, haystack.length);
  const matchers = [
    (a, b) => a === b,
    (a, b) => a.trimEnd() === b.trimEnd(),
    (a, b) => a.trim() === b.trim(),
  ];
  for (const eq of matchers) {
    if (eof) {
      const pos = haystack.length - needle.length;
      if (pos >= startIndex) {
        let ok = true;
        for (let k = 0; k < needle.length; k++) {
          if (!eq(haystack[pos + k], needle[k])) { ok = false; break; }
        }
        if (ok) return pos;
      }
    }
    for (let pos = startIndex; pos <= haystack.length - needle.length; pos++) {
      let ok = true;
      for (let k = 0; k < needle.length; k++) {
        if (!eq(haystack[pos + k], needle[k])) { ok = false; break; }
      }
      if (ok) return pos;
    }
  }
  return -1;
}

function applyChunks(filePath, originalContent, chunks) {
  const hasTrailingNewline = originalContent.endsWith("\n");
  const useCrlf = originalContent.includes("\r\n");
  const body = originalContent.replace(/\r\n/g, "\n");
  let lines = body === "" ? [] : (hasTrailingNewline ? body.slice(0, -1).split("\n") : body.split("\n"));
  let cursor = 0;
  for (const chunk of chunks) {
    let searchStart = cursor;
    if (chunk.header) {
      const hdrIdx = findSequence(lines, [chunk.header], cursor, false);
      if (hdrIdx !== -1) searchStart = hdrIdx + 1;
    }
    let idx = findSequence(lines, chunk.oldLines, searchStart, chunk.eof);
    if (idx === -1 && searchStart > 0) {
      idx = findSequence(lines, chunk.oldLines, 0, chunk.eof);
    }
    if (idx === -1) {
      throw new Error(`Failed to locate hunk in '${filePath}'`);
    }
    lines = [...lines.slice(0, idx), ...chunk.newLines, ...lines.slice(idx + chunk.oldLines.length)];
    cursor = idx + chunk.newLines.length;
  }
  const eol = useCrlf ? "\r\n" : "\n";
  return lines.length ? lines.join(eol) + eol : "";
}

export default function (pi) {
  pi.registerTool({
    name: "apply_patch",
    label: "Apply Patch",
    description:
      "Create, update, move, or delete workspace files in one call using Codex apply_patch format. Changes are applied in order after validation.",
    promptSnippet: "Create, update, move, or delete multiple files in one call using *** Begin Patch ... *** End Patch",
    promptGuidelines: [
      "Prefer apply_patch when creating or updating multiple files or making targeted multi-hunk edits in one turn.",
    ],
    parameters: PATCH_SCHEMA,
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const rootReal = fs.realpathSync(ctx.cwd);
      const ops = parsePatch(params.patch);
      // Dry-run every operation in memory before mutating disk.
      const virtualFiles = new Map();
      const readVirtual = (absPath) => {
        if (virtualFiles.has(absPath)) {
          const val = virtualFiles.get(absPath);
          if (val === null) throw new Error(`File already deleted in patch: ${absPath}`);
          return val;
        }
        return fs.readFileSync(absPath, "utf8");
      };
      const existsVirtual = (absPath) => {
        if (virtualFiles.has(absPath)) return virtualFiles.get(absPath) !== null;
        return fs.existsSync(absPath);
      };
      const actions = [];
      const summary = [];
      for (const op of ops) {
        const abs = resolveInside(rootReal, ctx.cwd, op.path);
        if (op.kind === "add") {
          if (existsVirtual(abs)) {
            throw new Error(`Add File target already exists: ${op.path}`);
          }
          const content = op.lines.length ? op.lines.join("\n") + "\n" : "";
          virtualFiles.set(abs, content);
          actions.push({ kind: "write", abs, content });
          summary.push(`A ${op.path}`);
        } else if (op.kind === "delete") {
          if (!existsVirtual(abs)) {
            throw new Error(`Delete File target does not exist: ${op.path}`);
          }
          virtualFiles.set(abs, null);
          actions.push({ kind: "delete", abs });
          summary.push(`D ${op.path}`);
        } else if (op.kind === "update") {
          if (!existsVirtual(abs)) {
            throw new Error(`Update File target does not exist: ${op.path}`);
          }
          const current = readVirtual(abs);
          const updated = op.chunks.length ? applyChunks(op.path, current, op.chunks) : current;
          if (op.moveTo !== null) {
            const dest = resolveInside(rootReal, ctx.cwd, op.moveTo);
            virtualFiles.set(abs, null);
            virtualFiles.set(dest, updated);
            actions.push({ kind: "write", abs: dest, content: updated });
            if (dest !== abs) actions.push({ kind: "delete", abs });
            summary.push(`M ${op.path} -> ${op.moveTo}`);
          } else {
            virtualFiles.set(abs, updated);
            actions.push({ kind: "write", abs, content: updated });
            summary.push(`M ${op.path}`);
          }
        }
      }
      const applied = [];
      for (const action of actions) {
        const label = `${action.kind} ${path.relative(rootReal, action.abs)}`;
        try {
          if (action.kind === "write") {
            fs.mkdirSync(path.dirname(action.abs), { recursive: true });
            fs.writeFileSync(action.abs, action.content, "utf8");
          } else if (action.kind === "delete") {
            fs.unlinkSync(action.abs);
          }
        } catch (error) {
          throw new Error(`Failed to ${label}: ${error.message}\nCompleted actions:\n${applied.join("\n") || "(none)"}`);
        }
        applied.push(label);
      }
      return {
        content: [{ type: "text", text: "Success. Updated the following files:\n" + summary.join("\n") }],
      };
    },
  });
}
'''


def stage(observation_proof):
    """Write the readonly (0o400) apply_patch extension beside the observer."""
    destination = Path(extension_path(observation_proof['extension']))
    temporary = destination.with_name(destination.name + '-' + os.urandom(8).hex())
    data = extension_source().encode('utf-8')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o400)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return dict(version=1, path=str(destination),
        sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data))
