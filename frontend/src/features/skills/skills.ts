export const skillsPath = '/skills';
export const treeHash = /^[0-9a-f]{64}$/;

export interface SkillPackage {
  id: string;
  name: string;
  path?: string;
  virtual_path: string;
  description?: string;
  enabled: boolean;
  resolved_revision?: string;
}
