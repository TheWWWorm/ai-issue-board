export interface Task {
  id: string;
  title: string;
  status: string;
  type: string;
  priority: number | null;
  source: string;
  area: string;
  worker?: string;
  bundle: string | null;
  tags: string[];
  notes_count: number;
  images_count: number;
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
  links: Link[];
  auto_links: Link[];
  similar: { id: string; score: number }[];
  fix?: { body: string; label: string; path?: string };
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
  replies: (Note & { images?: string[] })[];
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
    statuses: string[];
    types: string[];
    stale_server: boolean;
    sync_error: string;
  };
}
export interface Project {
  slug: string;
  name: string;
  waiting: number;
}
export interface Worker {
  name: string;
  kind: string;
  seen: string;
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
  { state: 'new', name: 'New', color: 'gray' },
  { state: 'active', name: 'Active', color: 'blue' },
  { state: 'fixed', name: 'Fixed in source', color: 'amber' },
  { state: 'tested', name: 'Passed in editor', color: 'violet' },
  { state: 'verified', name: 'Passed in package', color: 'teal' },
  { state: 'closed', name: 'Closed', color: 'green' },
];
export const labels: Record<string, string> = Object.fromEntries(
  lanes.map((l) => [l.state, l.name]),
);
export const classicItem = (id: string) => 'classic#board?item=' + encodeURIComponent(id);
