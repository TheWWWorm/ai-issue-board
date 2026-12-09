import { Injectable, computed, inject, signal } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { firstValueFrom } from 'rxjs';
import { Detail, Snapshot, Team, Project } from './models';

@Injectable({ providedIn: 'root' })
export class Store {
  private http = inject(HttpClient);
  readonly board = signal<Snapshot | null>(null);
  readonly team = signal<Team>({ workers: [], messages: [] });
  readonly directory = signal<{ current: string; projects: Project[]; actor?: string }>({
    current: '',
    projects: [],
  });
  readonly globalTeam = signal<Team>({ workers: [], messages: [] });
  readonly actor = signal(localStorage.getItem('issue-lab.worker') || '');
  readonly joined = computed(
    () => !!this.directory().actor || this.globalTeam().workers.some((w) => w.name === this.actor()),
  );
  readonly error = signal('');
  readonly online = signal(false);
  readonly selected = signal<Detail | null>(null);
  readonly byId = computed(() => new Map(this.items().map((t) => [t.id, t])));
  /** Each worker's display name (a creature name or one the owner chose), by handle. */
  readonly names = computed(
    () =>
      new Map(
        [...this.globalTeam().workers, ...this.team().workers]
          .filter((w) => w.display)
          .map((w) => [w.name, w.display!]),
      ),
  );
  displayName(handle: string) {
    return this.names().get(handle) || handle;
  }
  followIssue(event: MouseEvent, id: string) {
    if (
      event.button === 0 &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.shiftKey &&
      !event.altKey
    ) {
      event.preventDefault();
      void this.open(id);
    }
  }
  readonly items = computed(() => this.board()?.items ?? []);
  readonly dialog = signal<'' | 'new' | 'join' | 'detail' | 'project'>('');
  private serial = 0;
  private refreshing = false;
  private detailSerial = 0;

  async request<T>(method: string, path: string, body?: unknown) {
    return firstValueFrom(
      this.http.request<T>(method, 'api/' + path, {
        body,
        headers: { 'X-Board-Worker': this.actor() || 'human' },
      }),
    );
  }
  async refresh(force = false) {
    if (this.refreshing && !force) return;
    this.refreshing = true;
    const serial = ++this.serial;
    try {
      const [rev, team, directory, globalTeam] = await Promise.all([
        this.request<{ rev: string }>('GET', 'rev'),
        this.request<Team>('GET', 'team'),
        this.request<{ current: string; projects: Project[]; actor?: string }>('GET', 'workspace'),
        this.request<Team>('GET', 'workspace/team'),
      ]);
      const changed = force || rev.rev !== this.board()?.rev;
      const board = changed ? await this.request<Snapshot>('GET', 'board') : null;
      if (serial !== this.serial) return;
      if (board) this.board.set(board);
      this.team.set(team);
      if (directory.actor) this.actor.set(directory.actor);
      this.directory.set(directory);
      this.globalTeam.set(globalTeam);
      this.online.set(true);
      if (board && this.selected() && this.dialog() === 'detail')
        await this.open(this.selected()!.id);
    } catch (error) {
      if (serial === this.serial) {
        this.online.set(false);
        // The connection indicator covers interrupted polls while the board stays usable.
        if (!this.board() || !(error instanceof HttpErrorResponse && error.status === 0))
          this.report(error);
      }
    } finally {
      if (serial === this.serial) this.refreshing = false;
    }
  }
  report(error: unknown) {
    this.error.set(
      error instanceof HttpErrorResponse
        ? error.error?.error || error.message
        : error instanceof Error
          ? error.message
          : String(error),
    );
  }
  async change(method: string, path: string, body: unknown) {
    try {
      await this.request(method, path, body);
      this.error.set('');
      await this.refresh(true);
      return true;
    } catch (error) {
      this.report(error);
      return false;
    }
  }
  async open(id: string, updateUrl = true) {
    const serial = ++this.detailSerial;
    try {
      const detail = await this.request<Detail>('GET', 'items/' + encodeURIComponent(id));
      if (serial === this.detailSerial) {
        this.selected.set(detail);
        this.dialog.set('detail');
        const url = new URL(location.href);
        if (updateUrl && url.searchParams.get('issue') !== id) {
          if (this.directory().current)
            url.pathname = '/p/' + encodeURIComponent(this.directory().current) + '/';
          url.searchParams.set('issue', id);
          history.pushState(null, '', url);
        }
      }
    } catch (error) {
      this.report(error);
    }
  }
  projectUrl(slug: string, tab = 'board', issue = '') {
    return (
      '/p/' +
      encodeURIComponent(slug) +
      '/' +
      (issue ? '?issue=' + encodeURIComponent(issue) : '') +
      '#' +
      tab
    );
  }
  issueUrl(id: string) {
    return this.projectUrl(this.directory().current, 'board', id);
  }
  readonly pendingByIssue = computed(() => {
    const counts = new Map<string, number>();
    for (const q of this.board()?.questions || [])
      if (q.state === 'open') for (const id of q.items) counts.set(id, (counts.get(id) || 0) + 1);
    return counts;
  });
  questionCount = computed(
    () => this.board()?.questions.filter((q) => q.state === 'open').length || 0,
  );
  close(clearUrl = true) {
    this.detailSerial++;
    this.selected.set(null);
    this.dialog.set('');
    const url = new URL(location.href);
    if (clearUrl && url.searchParams.has('issue')) {
      url.searchParams.delete('issue');
      history.replaceState(null, '', url);
    }
  }
  async join(name: string, kind: string) {
    if (await this.change('POST', 'team/join', { worker: name, kind })) {
      this.actor.set(name.toLowerCase().trim());
      localStorage.setItem('issue-lab.worker', this.actor());
      return true;
    }
    return false;
  }
}
