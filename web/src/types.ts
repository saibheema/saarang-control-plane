export type PageId =
  | 'New Run'
  | 'Pipelines'
  | 'Approvals'
  | 'Job'
  | 'Linear'
  | 'Agents'
  | 'Configurables'
  | 'System';

export type JobTabId =
  | 'Checklist'
  | 'Agent Work'
  | 'Hawkeye'
  | 'Drawit'
  | 'Timeline'
  | 'Diff'
  | 'Evidence'
  | 'History'
  | 'Dependency graph';

export type SystemTabId = 'Health' | 'Spend' | 'Analytics' | 'Playbooks' | 'Activity';

export interface JobEvent {
  id: number;
  job: number;
  revision: number;
  attempt: number;
  created: number;
  run_id: string;
  kind: string;
  stage: string;
  status: string;
  detail?: Record<string, unknown>;
}

export interface JobPlan {
  assigned_skills?: string[];
  change?: string;
  question?: string;
  branch?: string;
  commit?: string;
  graphify?: { nodes: number; edges: number; indexed_paths: string[] };
  file?: string;
  files?: string[];
  scope?: string[];
  checks?: string[];
  expected_checks?: string[];
  test_command?: string;
  critic?: string;
  judge?: string;
  assessment?: { passed: boolean; critic?: string; judge?: string };
}

export interface JobEvidence {
  critic?: string;
  error?: string;
  changes?: Record<string, string>;
  passed?: boolean;
  diff?: string;
  review?: string;
  candidate?: string;
  base?: string;
  before?: Verification;
  after?: Verification;
  usage?: { input_tokens?: number; output_tokens?: number };
  cost?: number | null;
}

export interface Verification {
  checks?: Record<string, boolean> | boolean[];
  exit?: number;
  output?: string;
}

export interface DrawitArtifact {
  run_id: string;
  revision: number;
  attempt: number;
  candidate: string;
  reviewer: string;
  created: number;
  sources: string[];
  status: 'ready' | 'failed';
  svg?: string;
  reason?: string;
}

export interface JobRecord {
  id: number;
  ticket: string;
  task: string;
  revision: number;
  attempt: number;
  state: string;
  approval?: string;
  pr?: string | null;
  pr_status?: string;
  publication_error?: string | null;
  repository?: string;
  branch?: string;
  tier?: string;
  story?: boolean;
  executor?: string;
  plan?: JobPlan | null;
  evidence?: JobEvidence | null;
  drawit?: DrawitArtifact[];
}

export interface AgentRoleConfig {
  provider: string;
  model: string;
}

export interface PreflightEntry {
  role: string;
  provider: string;
  model: string;
  ok: boolean;
  detail?: string;
}

export interface PlannerTraceItem {
  id: string | number;
  stage: string;
  task_id?: string | null;
  attempt?: number | null;
  status: string;
  run_id?: string | null;
  timestamp?: string;
}

export interface SnapshotData {
  version?: string;
  mode: string;
  runner?: boolean;
  generation: number;
  desktop?: boolean;
  factory?: boolean;
  repository?: string | null;
  planner_scope?: string | null;
  coding_provider?: string;
  sample?: string;
  cloud_enabled?: boolean;
  linear_configured?: boolean;
  linear_writer?: boolean;
  restart_required?: boolean;
  fault?: string | null;
  event_cursor?: string;
  parallel_pool?: ParallelPoolStatus;
  workspaces?: WorkspaceEntry[];
  playbooks?: PlaybookRule[];
  jobs: JobRecord[];
  runs_dashboard?: DashboardPayload;
  events: JobEvent[];
  planner_timelines?: Record<string, PlannerTraceItem[]>;
  pending_creations?: Array<Record<string, unknown>>;
  linear_retries?: Record<string, unknown>;
  agent_config?: Record<string, AgentRoleConfig>;
  available_providers?: string[];
  provider_models?: Record<string, string[]>;
  preflight?: Record<string, PreflightEntry>;
  principal?: { subject: string; role: string; auth_method?: string };
  governance?: {
    allowed_providers?: string[];
    allowed_models?: string[];
    max_job_cost_usd?: number | null;
    max_daily_cost_usd?: number | null;
    require_four_eyes?: boolean;
  };
  spend?: {
    total_input_tokens?: number;
    total_output_tokens?: number;
    total_cost_usd?: number | null;
    jobs?: Array<{
      job: number;
      input_tokens: number;
      output_tokens: number;
      cost?: number | null;
    }>;
  };
}

export interface MatrixCell {
  status: string;
  comment: string;
}

export interface MatrixChildRow {
  id: string;
  label: string;
  cells: Record<string, MatrixCell>;
}

export interface MatrixParentRow {
  id: string;
  label: string;
  cells: Record<string, MatrixCell>;
  children: MatrixChildRow[];
}

export interface ChecklistMatrix {
  agents: string[];
  rows: MatrixParentRow[];
}

export interface DashboardStage {
  name: string;
  status: string;
  elapsed_ms?: number | null;
}

export interface DashboardChecklistItem {
  id: string;
  label: string;
  status: string;
  role?: string;
  reason?: string;
}

export interface PlaybookRule {
  id: string;
  rule: string;
  scope: 'org' | 'division' | 'project' | 'repo';
  repository: string;
  file_hint: string;
  source_kind: string;
  actor: string;
  enabled: boolean;
  hits: number;
  created_at?: string;
}

export interface LiveLogEntry {
  ts: string;
  event: string;
  stage: string;
  job_id?: number;
  message: string;
}

export interface ParallelPoolStatus {
  max_workers: number;
  active_count: number;
  active_job_ids: Array<number | string>;
  available_slots: number;
}

export interface WorkspaceEntry {
  skills?: string[];
  id: string;
  org: string;
  division?: string | null;
  project?: string | null;
  repository: string;
  lineage: string[];
  default_branch?: string;
  stack?: string;
  test_command?: string;
  graphify?: { commit: string; indexed_at: number; nodes: number; edges: number };
}

export interface BranchConflictItem {
  other_job_id: number;
  other_ticket: string;
  other_state: string;
  other_branch: string;
  other_pr?: string | null;
  target_branch: string;
  overlapping_files: string[];
  git_conflicts: string[];
  merge_order: number[];
  clean_merge_guide: string;
}

export interface BranchConflictReport {
  job_id?: number;
  repository: string;
  branch: string;
  has_conflicts: boolean;
  conflict_count: number;
  conflicts: BranchConflictItem[];
  pr_comment_markdown: string;
}

export interface AnalyticsPayload {
  version?: string;
  parallel_pool?: ParallelPoolStatus;
  total_runs: number;
  verified_runs: number;
  first_pass_rate: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_cost_usd: number;
  cost_per_verified_run_usd: number;
  stage_waterfall: Array<{ stage: string; samples: number; avg_ms: number; max_ms: number }>;
  recent_spans: Array<{
    trace_id: string;
    span_id: string;
    name: string;
    duration_ms: number;
    status: string;
    attributes?: Record<string, unknown>;
  }>;
}

export interface DashboardRun {
  attempt?: number;
  approved_by?: string | null;
  work?: {
    commit?: string;
    sources?: string[];
    goal?: string;
    problem?: string;
    solution?: string;
    requirements?: { id: string; statement: string; source: string }[];
    decisions?: { choice: string; rationale: string; source: string }[];
    tasks?: { id: string; action: string; files: string[]; steps: string[]; deliverable: string }[];
    acceptance?: { id: string; given: string; when: string; expect: string; test_file: string; test_case: string }[];
    findings?: { stage: string; message: string }[];
  };
  run_id: string;
  source: string;
  job_id?: number | null;
  ticket?: string;
  task: string;
  repository?: string;
  revision?: number;
  status: string;
  state?: string;
  tier?: string;
  tier_name?: string;
  model_size?: string;
  skills?: string[];
  branch_conflicts?: BranchConflictReport;
  updated?: number | string | null;
  updated_at?: number | string | null;
  providers?: string[];
  models?: string[];
  stages: DashboardStage[];
  checklist: DashboardChecklistItem[];
  checklist_summary: { total: number; passed: number; failed: number; pending: number };
  check_summary: { total: number; passed: number; failed: number; pending: number };
  checklist_matrix?: ChecklistMatrix;
  agent_work?: Array<{
    stage?: string;
    agent?: string;
    kind?: string;
    status?: string;
    timestamp?: number | string | null;
  }>;
}

export interface DashboardPayload {
  summary: {
    total: number;
    running: number;
    waiting: number;
    passed: number;
    failed: number;
    paused: number;
  };
  runs: DashboardRun[];
  total_filtered?: number;
  page?: number;
  limit?: number;
}
