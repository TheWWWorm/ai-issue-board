import { Component, DestroyRef, inject, signal } from '@angular/core';
import { Store } from './store';
import { Icon } from './icon';
import { TaskBoard } from './tasks/task-board';
import { Collaboration } from './team/collaboration';
import { Records } from './records/records';
import { RecordSources } from './records/record-sources';
import { GitHubSource } from './records/github-source';
import { TaskDialog } from './tasks/task-dialog';

const navigation = [
  { name: 'Issue board', key: 'board', icon: 'columns-3' },
  { name: 'Messages', key: 'messages', icon: 'messages-square' },
  { name: 'Workers', key: 'workers', icon: 'users-round' },
  { name: 'Questions', key: 'questions', icon: 'circle-help' },
  { name: 'Bundles', key: 'bundles', icon: 'layers-3' },
  { name: 'Sources', key: 'sources', icon: 'folder-open' },
  { name: 'Activity', key: 'activity', icon: 'activity' },
];
@Component({
  selector: 'app-root',
  imports: [Icon, TaskBoard, Collaboration, Records, RecordSources, GitHubSource, TaskDialog],
  templateUrl: './app.html',
  styleUrl: './app.css',
})
export class App {
  readonly store = inject(Store);
  readonly nav = navigation;
  theme = signal(localStorage.getItem('board-theme') || 'system');
  setTheme(value: string) {
    this.theme.set(value);
    localStorage.setItem('board-theme', value);
    document.documentElement.dataset['theme'] = value;
  }
  switchProject(key: string) {
    if (key === '__new__') {
      this.store.dialog.set('project');
      return;
    }
    if (!key) return;
    const url = new URL(this.store.projectUrl(key, this.tab()), location.origin);
    if (this.tab() === 'messages' && new URLSearchParams(location.search).get('room') === 'project')
      url.searchParams.set('room', 'project');
    location.assign(url);
  }
  readonly tab = signal('board');
  readonly mobileNav = signal(false);
  readonly workspace = navigation.slice(0, 3);
  readonly tracking = navigation.slice(3);
  constructor() {
    const read = () => {
      const [view, query] = location.hash.slice(1).split('?');
      if (view === 'list' || (query && ['board', 'list', 'questions', 'bundles'].includes(view))) {
        location.replace('classic' + location.hash);
        return;
      }
      this.tab.set(this.nav.some((n) => n.key === view) ? view : 'board');
      this.mobileNav.set(false);
      const issue = new URLSearchParams(location.search).get('issue');
      this.store.close(false);
      if (issue) void this.store.open(issue, false);
    };
    read();
    window.addEventListener('hashchange', read);
    window.addEventListener('popstate', read);
    void this.store.refresh();
    const timer = setInterval(() => {
      if (!document.hidden) void this.store.refresh();
    }, 4000);
    inject(DestroyRef).onDestroy(() => {
      clearInterval(timer);
      window.removeEventListener('hashchange', read);
      window.removeEventListener('popstate', read);
    });
  }
}
