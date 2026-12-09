export interface Task {
  id: string;
  title: string;
  status: string;
  type: string;
  priority: number | null;
  source: string;
  area: string;
  worker?: string;
  author?: string;
  claimed_at: string;
  bundle: string | null;
  tags: string[];
  notes_count: number;
  images_count: number;
  has_fix?: boolean;
  created: string;
  updated: string;
}
export interface Note {
  images?: string[];
  by: string;
  at: string;
  text: string;
}
export interface Link {
  title: string;
  url: string;
}
export interface Detail extends Task {
  body: string;
  url?: string;
  path?: string;
  line?: number;
  thread?: { author: string; at: string; body: string }[];
  notes: Note[];
  images: { file: string }[];
  files?: { file: string }[];
  links: Link[];
  auto_links: Link[];
  similar: { id: string; score: number }[];
  fix?: { body: string; label: string; path?: string; line?: number };
}
export interface Question {
  id: string;
  title: string;
  context: string;
  state: string;
  links: Link[];
  asked_by: string;
  asked_at: string;
  items: string[];
  options: string[];
  replies: (Note & { images?: string[]; role?: string })[];
  images: string[];
}
export interface Bundle {
  id: string;
  title: string;
  description: string;
  links: Link[];
}
export interface Snapshot {
  rev: string;
  items: Task[];
  bundles: Bundle[];
  questions: Question[];
  meta: {
    project: string;
    repo: string;
    code_repo: string;
    synced: string;
    via: string;
    statuses: string[];
    claim_limit: number;
    claim_stale_seconds: number;
    types: string[];
    stale_server: boolean;
    sync_error: string;
    record_commit: string;
    records: { prefix: string; label: string; path: string; missing: boolean; count: number }[];
  };
}
export interface Project {
  slug: string;
  name: string;
  waiting: number;
}
export interface ActivityLine {
  id: number;
  worker?: string;
  item: string;
  /** step (worker lifecycle), text (agent says), tool (a call), result or error (its outcome). */
  kind: 'step' | 'text' | 'tool' | 'result' | 'error';
  text: string;
  /** Attached output: command output, search results, a diff or a todo list. */
  body: string;
  at: string;
}
export interface Worker {
  name: string;
  /** Friendly name shown beside the handle: a creature name by default, renameable. */
  display?: string;
  kind: string;
  seen: string;
  doing?: ActivityLine | null;
}
export interface Message {
  images: string[];
  id: number;
  author: string;
  recipient: string;
  item: string;
  text: string;
  at: string;
}
export interface Team {
  workers: Worker[];
  messages: Message[];
}
export const lanes = [
  { state: 'new', name: 'New' },
  { state: 'active', name: 'Active' },
  { state: 'fixed', name: 'Fixed in source' },
  { state: 'tested', name: 'Passed in editor' },
  { state: 'verified', name: 'Passed in package' },
  { state: 'closed', name: 'Closed' },
];
export const labels: Record<string, string> = Object.fromEntries(
  lanes.map((l) => [l.state, l.name]),
);
export const classicItem = (id: string) => 'classic#board?item=' + encodeURIComponent(id);
/** Icons shown beside the text label of each stage, priority, type and question state. */
export const stageIcons: Record<string, string> = {
  new: 'circle-dashed',
  active: 'circle-dot',
  fixed: 'git-commit-horizontal',
  tested: 'circle-check',
  verified: 'package-check',
  closed: 'circle-slash-2',
};
export const priorityIcons: Record<number, string> = {
  1: 'triangle-alert',
  2: 'signal-high',
  3: 'signal-medium',
  4: 'signal-low',
};
export const typeIcons: Record<string, string> = {
  bug: 'bug',
  feature: 'sparkles',
  task: 'list-todo',
  issue: 'circle-help',
  finding: 'scan-search',
};
export const typeIcon = (type: string) => typeIcons[type] || 'circle-help';
export const questionIcons: Record<string, string> = {
  open: 'message-circle-question',
  answered: 'circle-check',
  closed: 'circle-slash-2',
};
export const initials = (name: string) =>
  (name.match(/[a-z0-9]+/gi) || [name]).slice(0, 2).map((w) => w[0]).join('').toUpperCase() ||
  name.slice(0, 2).toUpperCase();
