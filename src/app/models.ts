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
  notes: Note[];
  images: { file: string }[];
  links: Link[];
  auto_links: Link[];
  similar: { id: string; score: number }[];
  fix?: { body: string; label: string };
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
  { name: 'Backlog', states: ['new'], color: 'gray' },
  { name: 'In progress', states: ['active'], color: 'blue' },
  { name: 'In review', states: ['fixed', 'tested', 'verified'], color: 'amber' },
  { name: 'Done', states: ['closed'], color: 'green' },
];
export const labels: Record<string, string> = {
  new: 'New',
  active: 'Active',
  fixed: 'Fixed',
  tested: 'Tested',
  verified: 'Verified',
  closed: 'Closed',
};
export const classicItem = (id: string) => 'classic#board?item=' + encodeURIComponent(id);
