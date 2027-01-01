import { shortEvidence, type RunDiagnostic } from './ticket';

const verificationFailed = /^The verification stage explicitly reported false\.?$/i;
const genericExit = /^Stage .+ exited with code -?\d+\.?$/i;
const mismatch = /\bexpected\s+(.+?)(?:,\s*|\s+)got\s+(.+)$/i;
const failureLine = /\b(?:\w*Error|\w*Exception|failed|fatal|assertion)\b|错误|异常|失败/i;

function compactField(text: string, limit: number) {
  const field = text.replace(/\s+/g, ' ').trim();
  return field.length > limit ? `${field.slice(0, limit - 1)}…` : field;
}

export function outputFailureSummary(outputs: string[]) {
  let failure = '';
  for (const output of outputs) {
    for (const raw of output.split(/\r?\n/)) {
      const line = raw.trim();
      const difference = mismatch.exec(line);
      if (difference) {
        const context = compactField(line.slice(0, difference.index), 48);
        return `${context ? context + ' ' : ''}预期 ${compactField(difference[1], 62)}，实际 ${compactField(difference[2], 62)}`;
      }
      if (failureLine.test(line)) failure ||= shortEvidence(line);
    }
  }
  return failure;
}

export function diagnosticFailureSummary(diagnostic: RunDiagnostic) {
  const error = diagnostic.error.trim();
  if (error && error !== diagnostic.code && !verificationFailed.test(error) && !genericExit.test(error)) {
    return outputFailureSummary([error]) || shortEvidence(error);
  }
  const report = diagnostic.report_excerpt?.trim();
  if (report && !report.startsWith('{') && !report.startsWith('[')) {
    return outputFailureSummary([report]) || shortEvidence(report);
  }
  return '';
}

export function genericFailureSummary(diagnostic: RunDiagnostic) {
  const error = diagnostic.error.trim();
  if (verificationFailed.test(error)) return '独立校验未通过。';
  if (typeof diagnostic.exit_code === 'number' && diagnostic.exit_code !== 0) {
    return `退出码 ${diagnostic.exit_code}`;
  }
  return error !== diagnostic.code ? shortEvidence(error) : '';
}

export function failureOutputKeys(diagnostic: RunDiagnostic) {
  if (!diagnostic.stage || !['failed', 'unverified', 'invalid_stage_report'].includes(diagnostic.code)) return [];
  const streams = new Map<string, string>();
  let sample = '';
  for (const key of diagnostic.artifacts ?? []) {
    const match = /^([1-9]\d*)\/([^/]+)\/(stderr|stdout)$/.exec(key);
    if (!match || match[2] !== diagnostic.stage) continue;
    if (sample && match[1] !== sample) return [];
    sample = match[1];
    streams.set(match[3], key);
  }
  return [streams.get('stderr'), streams.get('stdout')].filter((key): key is string => !!key);
}
