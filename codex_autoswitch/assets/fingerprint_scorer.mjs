/**
 * Local offline fingerprint scorer runner for Codex AutoSwitch.
 *
 * Uses hash-verified MIT upstream modules cached under `data/fingerprint/v1/`
 * (Ikaleio/lm-detector + xqy2006/ModelTrace). Runs 100% locally with zero
 * network traffic and zero credential exposure.
 *
 * Stdin JSON:
 *   {
 *     "cache_dir": "E:/.../data/fingerprint",
 *     "target_model": "gpt-6.3-astra",
 *     "outputs": [{"text": "...", "expected_count": 128}, ...],
 *     "margin_below": 0.5
 *   }
 *
 * Stdout JSON:
 *   Structured scoring verdict, top candidates, margin, and followup decision.
 */

import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { pathToFileURL } from "node:url";

const MERGED_GROUP_ID = "gpt-6-astra";
const MERGED_MEMBERS = new Set(["gpt-6-astra", "gpt-6.1-sol"]);

function canonical(modelId) {
  const key = String(modelId || "").trim().toLowerCase();
  if (MERGED_MEMBERS.has(key)) return MERGED_GROUP_ID;
  return key;
}

function displayLabel(modelId, bankMap) {
  const canon = canonical(modelId);
  if (canon === MERGED_GROUP_ID) {
    return "gpt-6-astra / gpt-6.1-sol";
  }
  return bankMap.get(canon) || bankMap.get(modelId) || String(modelId || "");
}

function sha256Hex(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

function readAllStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    process.stdin.on("data", (chunk) => chunks.push(chunk));
    process.stdin.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    process.stdin.on("error", reject);
  });
}

async function main() {
  const rawInput = await readAllStdin();
  const payload = JSON.parse(rawInput || "{}");
  const cacheDir = path.resolve(String(payload.cache_dir || ""));
  const v1Dir = path.join(cacheDir, "v1");
  const targetModelRaw = String(payload.target_model || "gpt-6.3-astra").trim();
  const targetCanon = canonical(targetModelRaw);
  const outputs = Array.isArray(payload.outputs) ? payload.outputs : [];
  const marginBelow = Number.isFinite(Number(payload.margin_below))
    ? Number(payload.margin_below)
    : 0.5;

  const manifestPath = path.join(v1Dir, "asset-manifest.json");
  if (!fs.existsSync(manifestPath)) {
    throw new Error(`Fingerprint manifest missing at ${manifestPath}`);
  }
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));

  function readVerified(relPath) {
    const absPath = path.join(v1Dir, ...relPath.split("/"));
    if (!fs.existsSync(absPath)) {
      throw new Error(`Missing cached fingerprint asset: ${relPath}`);
    }
    const bytes = fs.readFileSync(absPath);
    const expected = manifest?.assets?.[relPath]?.sha256;
    if (expected && sha256Hex(bytes) !== expected) {
      throw new Error(`SHA-256 verification failed for ${relPath}`);
    }
    return bytes;
  }

  const detectorBytes = readVerified("data/detector.bin");
  const primaryBytes = readVerified("data/primary.json");
  const modeltraceBytes = readVerified("data/modeltrace.json");

  const importVendor = (name) =>
    import(pathToFileURL(path.join(v1Dir, "vendor", name)).href);

  const [
    { decodeDetector },
    { analyzeSharedOutputs },
    { parseNumbers },
    { analyzeGlobalOutputs },
    rerankRuntime,
  ] = await Promise.all([
    importVendor("detector-codec.mjs"),
    importVendor("shared-detector.mjs"),
    importVendor("fingerprint-core.mjs"),
    importVendor("modeltrace-core.mjs"),
    import(pathToFileURL(path.join(v1Dir, "rerank-runtime.mjs")).href),
  ]);

  let rerankReady = false;
  try {
    rerankReady = Boolean(await rerankRuntime.prepareRerank());
  } catch {
    rerankReady = false;
  }

  const rawDetector = decodeDetector(
    new Uint8Array(detectorBytes.buffer, detectorBytes.byteOffset, detectorBytes.byteLength)
  );
  const detector =
    rawDetector.rerank && !rerankReady
      ? { ...rawDetector, rerank: undefined }
      : rawDetector;
  const primaryBank = JSON.parse(primaryBytes.toString("utf8"));
  const secondaryBank = JSON.parse(modeltraceBytes.toString("utf8"));

  const bankMap = new Map();
  for (const m of primaryBank.models || []) {
    if (m && m.id) {
      bankMap.set(String(m.id).toLowerCase(), String(m.display_name || m.id));
    }
  }

  const targetSupported = Boolean(
    (primaryBank.models || []).some((m) => canonical(m.id) === targetCanon)
  );

  // Prepare outputs using the same minimum/trim rules as ModelDial adaptive128-v2
  const diagnostics = outputs.map((o) => {
    const expected = Math.max(80, Number(o?.expected_count || 128));
    const minimum = Math.max(80, Math.ceil(expected * 0.55));
    const nums = parseNumbers(String(o?.text || ""));
    const accepted = nums.length >= minimum;
    return {
      parsed: nums.length,
      expected,
      minimum,
      accepted,
      used: accepted ? Math.min(nums.length, expected) : 0,
      extra: Math.max(0, nums.length - expected),
    };
  });

  const preparedPrimary = outputs.map((o, i) => {
    const diag = diagnostics[i];
    const text = String(o?.text || "");
    return {
      text: !diag.accepted
        ? ""
        : diag.extra
          ? parseNumbers(text).slice(0, diag.expected).join(", ")
          : text,
      expected_count: diag.expected,
    };
  });

  const shared = analyzeSharedOutputs(preparedPrimary, primaryBank, detector, {
    allowPartial: true,
  });

  const primaryRanked = [];
  const seenCanon = new Set();
  for (const row of shared.results || []) {
    const c = canonical(row.model);
    if (seenCanon.has(c)) continue;
    seenCanon.add(c);
    primaryRanked.push({
      model: c,
      raw_model: String(row.model),
      label: displayLabel(c, bankMap),
      family: String(row.family || ""),
      score: Number.isFinite(row.score) ? Math.round(row.score * 1000) / 1000 : null,
      probability: Number.isFinite(row.probability)
        ? Math.round(row.probability * 10000) / 10000
        : null,
    });
  }

  // Supplemental ModelTrace cross-check (evaluated on the same replies; not an independent run)
  let supplementalTop1 = null;
  let supplementalCovered = false;
  let supplementalTargetSupported = false;
  try {
    const secIds = new Set(
      (secondaryBank.models || []).map((m) => canonical(m.id))
    );
    supplementalTargetSupported = secIds.has(targetCanon);
    supplementalCovered = primaryRanked.length > 0 && secIds.has(primaryRanked[0].model);
    const secInputs = outputs.map((o, i) => ({
      text: diagnostics[i].accepted ? String(o?.text || "") : "",
      expected_count: diagnostics[i].expected,
    }));
    const secRes = analyzeGlobalOutputs(secInputs, secondaryBank);
    if (secRes && Array.isArray(secRes.results) && secRes.results.length > 0) {
      supplementalTop1 = canonical(secRes.results[0].model);
    }
  } catch {
    supplementalTop1 = null;
  }

  const usedOutputs = Number(shared.used_outputs || 0);
  const decision =
    shared.decision ||
    (primaryRanked.length > 0 && usedOutputs === 3 ? "full" : "insufficient");
  const wasmRerankApplied = Boolean(
    rerankReady &&
      rawDetector.rerank &&
      decision === "full" &&
      outputs.length === 3 &&
      usedOutputs === 3 &&
      primaryRanked.length > 0
  );
  const engineMode = wasmRerankApplied
    ? "node_wasm"
    : decision === "partial"
      ? "node_partial"
      : "node_base";

  const margin =
    primaryRanked.length >= 2 &&
    Number.isFinite(primaryRanked[0].score) &&
    Number.isFinite(primaryRanked[1].score)
      ? Math.round((primaryRanked[0].score - primaryRanked[1].score) * 1000) / 1000
      : null;

  const fullIndex = primaryRanked.findIndex((r) => r.model === targetCanon);
  const targetRank = fullIndex >= 0 ? fullIndex + 1 : null;
  const top1Probability = primaryRanked[0]?.probability ?? null;
  const targetProbability =
    fullIndex >= 0 ? (primaryRanked[fullIndex]?.probability ?? null) : null;

  let verdict = "insufficient";
  let uncertainReason = null;
  if (shared.decision === "not_model") {
    verdict = "not_model";
  } else if (primaryRanked.length === 0) {
    verdict = "insufficient";
  } else if (targetRank === 1) {
    verdict = "match";
  } else if (targetRank === 2 || targetRank === 3) {
    verdict = "near";
  } else {
    const fullRerankCompleted =
      decision === "full" &&
      usedOutputs >= 3 &&
      (!rawDetector.rerank || wasmRerankApplied);
    const rankOutsideBoundary = targetRank === null || targetRank > 5;
    const strongSeparation =
      (margin !== null && margin >= 0.25) ||
      (top1Probability !== null && top1Probability >= 0.65);

    if (fullRerankCompleted && rankOutsideBoundary && strongSeparation) {
      verdict = "mismatch";
    } else {
      verdict = "uncertain";
      if (!fullRerankCompleted) {
        uncertainReason = "partial_rounds";
      } else if (!rankOutsideBoundary) {
        uncertainReason = "borderline_rank";
      } else {
        uncertainReason = "low_separation";
      }
    }
  }

  const followupReasons = [];
  if (!primaryRanked.length) {
    followupReasons.push("insufficient");
  } else {
    if (margin !== null && margin < marginBelow) {
      followupReasons.push("narrow-margin");
    }
    if (
      supplementalTargetSupported &&
      supplementalCovered &&
      supplementalTop1 &&
      primaryRanked[0].model !== supplementalTop1
    ) {
      followupReasons.push("shared-reference-disagreement");
    }
    if (
      decision === "partial" &&
      (verdict !== "match" || margin === null || margin < marginBelow)
    ) {
      followupReasons.push("require-full-rerank");
    }
  }

  const result = {
    ok: true,
    engine_mode: engineMode,
    decision,
    wasm_rerank_applied: wasmRerankApplied,
    verdict,
    uncertain_reason: uncertainReason,
    target_model: targetModelRaw,
    target_canonical: targetCanon,
    target_supported: targetSupported,
    target_rank: targetRank,
    top1_probability: top1Probability,
    target_probability: targetProbability,
    predicted_model: primaryRanked[0]?.model || null,
    predicted_label: primaryRanked[0]?.label || null,
    predicted_family: primaryRanked[0]?.family || null,
    top_candidates: primaryRanked.slice(0, 5),
    supplemental_top1: supplementalTop1,
    supplemental_target_supported: supplementalTargetSupported,
    supplemental_same_reply: true,
    margin,
    followup_recommended: followupReasons.length > 0,
    followup_reasons: followupReasons,
    used_outputs: usedOutputs,
    sequence_model_like: shared.sequence ? Boolean(shared.sequence.model_like) : null,
    diagnostics,
    reference_model_count: Array.isArray(primaryBank.models) ? primaryBank.models.length : 0,
  };

  process.stdout.write(JSON.stringify(result));
}

main().catch((err) => {
  process.stdout.write(
    JSON.stringify({
      ok: false,
      error: err && err.message ? err.message : String(err),
    })
  );
  process.exitCode = 1;
});
