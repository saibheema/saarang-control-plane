export type PageId =
  | 'New Run'
  | 'Pipelines'
  | 'Approvals'
  | 'Runs'
  | 'Job'
  | 'Linear'
  | 'Agents'
  | 'System';

export type JobTabId =
  | 'Checklist'
  | 'Timeline'
  | 'Diff'
  | 'Evidence'
  | 'History'
  | 'Dependency graph';

export type SystemTabId = 'Health' | 'Spend' | 'Activity';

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
  change?: string;
  question?: string;
  branch?: string;
  commit?: string;
  file?: string;
  files?: string[];
  scope?: string[];
  checks?: string[];
  expected_checks?: string[];
  test_command?: string;
  critic?: string;
  judge?: string;
}

export interface JobEvidence {
  passed?: boolean;
  diff?: string;
  review?: string;
  candidate?: string;
  base?: string;
  before?: { checks?: Record<string, boolean> | boolean[]; exit?: number };
  after?: { checks?: Record<string, boolean> | boolean[]; exit?: number };
  usage?: { input_tokens?: number; output_tokens?: number };
  cost?: number | null;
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
  story?: boolean;
  executor?: string;
  plan?: JobPlan | null;
  evidence?: JobEvidence | null;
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
  jobs: JobRecord[];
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

export interface DashboardRun {
  run_id: string;
  source: string;
  job_id?: number | null;
  ticket?: string;
  task: string;
  revision?: number;
  status: string;
  state?: string;
  updated?: number | string | null;
  updated_at?: number | string | null;
  providers?: string[];
  models?: string[];
  stages: DashboardStage[];
  checklist: DashboardChecklistItem[];
  checklist_summary: { total: number; passed: number; failed: number; pending: number };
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
