export const workspaceIdPattern = /^[0-9a-f]{32}$/;

export function isWorkspaceId(value: unknown): value is string {
  return typeof value === 'string' && value.length === 32 && workspaceIdPattern.test(value);
}
