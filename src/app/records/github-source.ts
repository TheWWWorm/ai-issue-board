import { Component, computed, inject, signal } from '@angular/core';
import { Store } from '../store';

interface GitHubSettings {
  repo: string;
  sync_minutes: number | null;
  token_set: boolean;
}

const SOURCES: Record<string, string> = {
  token: 'project token, with comments',
  gh: 'GitHub CLI, with comments',
  rest: 'public API, without comments',
};

@Component({
  selector: 'lab-github-source',
  templateUrl: './github-source.html',
  styleUrl: './github-source.css',
})
export class GitHubSource {
  readonly store = inject(Store);
  readonly settings = signal<GitHubSettings | null>(null);
  readonly busy = signal(false);
  readonly message = signal('');
  readonly meta = computed(() => this.store.board()?.meta);
  readonly via = computed(() => SOURCES[this.meta()?.via ?? ''] ?? this.meta()?.via ?? '');
  repo = '';
  minutes = '';
  token = '';
  clearToken = false;

  constructor() {
    void this.load();
  }

  private apply(settings: GitHubSettings) {
    this.settings.set(settings);
    this.repo = settings.repo;
    this.minutes = settings.sync_minutes === null ? '' : String(settings.sync_minutes);
    this.token = '';
    this.clearToken = false;
  }

  async load() {
    this.busy.set(true);
    try {
      this.apply(await this.store.request<GitHubSettings>('GET', 'github'));
    } catch (error) {
      this.store.report(error);
    } finally {
      this.busy.set(false);
    }
  }

  async save() {
    if (this.busy()) return;
    this.busy.set(true);
    this.message.set('');
    try {
      const minutes = this.minutes.trim();
      this.apply(
        await this.store.request<GitHubSettings>('PATCH', 'github', {
          repo: this.repo.trim(),
          sync_minutes: minutes === '' ? null : Number(minutes),
          ...(this.token.trim() ? { token: this.token.trim() } : {}),
          clear_token: this.clearToken,
        }),
      );
      this.store.error.set('');
      await this.store.refresh(true);
      this.message.set('GitHub settings saved.');
    } catch (error) {
      this.store.report(error);
    } finally {
      this.busy.set(false);
    }
  }

  async sync() {
    if (this.busy()) return;
    this.busy.set(true);
    this.message.set('');
    try {
      const result = await this.store.request<{ issues: number }>('POST', 'sync', {});
      this.store.error.set('');
      await this.store.refresh(true);
      this.message.set(`Fetched ${result.issues} GitHub issues.`);
    } catch (error) {
      this.store.report(error);
      await this.store.refresh(true);
    } finally {
      this.busy.set(false);
    }
  }
}
