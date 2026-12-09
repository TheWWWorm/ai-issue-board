import { AfterViewInit, Component, computed, ElementRef, inject, viewChild } from '@angular/core';
import { DatePipe } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { Attachments } from './attachments';
import { recordLink } from '../references';
import { SourceContent } from './source-content';
import { TaskFields } from './task-fields';
import { Store } from '../store';
import { Icon } from '../icon';
import { classicItem, initials, labels, priorityIcons, stageIcons, typeIcon } from '../models';

@Component({
  selector: 'lab-task-dialog',
  imports: [FormsModule, Icon, DatePipe, TaskFields, Attachments, SourceContent],
  templateUrl: './task-dialog.html',
  styleUrl: './task-dialog.css',
})
export class TaskDialog implements AfterViewInit {
  readonly store = inject(Store);
  readonly dialog = viewChild.required<ElementRef<HTMLElement>>('panel');
  readonly recordLink = recordLink;
  readonly classicItem = classicItem;
  readonly labels = labels;
  readonly stageIcons = stageIcons;
  readonly priorityIcons = priorityIcons;
  readonly typeIcon = typeIcon;
  readonly initials = initials;
  readonly recentNotes = computed(() => [...(this.store.selected()?.notes ?? [])].reverse());
  readonly issueFiles = computed(() => {
    const task = this.store.selected();
    return [
      ...new Set([
        ...(task?.images ?? []).map(({ file }) => file),
        ...(task?.files ?? []).map(({ file }) => 'files/' + file),
      ]),
    ];
  });
  attachToIssue(files: string[]) {
    const task = this.store.selected();
    if (task)
      void this.store.change('POST', 'items/' + task.id + '/images', {
        files,
        by: this.store.actor() || 'human',
      });
  }
  projectName = '';
  prefix = 'TASK';
  createProject = async () => {
    try {
      const result = await this.store.request<{ slug: string }>('POST', 'workspace/projects', {
        name: this.projectName,
        prefix: this.prefix.toUpperCase().trim(),
      });
      if (!this.listeners.signal.aborted) location.assign(this.store.projectUrl(result.slug));
    } catch (error) {
      this.store.report(error);
    }
  };
  title = '';
  body = '';
  area = '';
  type = 'task';
  priority = '';
  note = '';
  pictures: string[] = [];
  notePictures: string[] = [];
  name = this.store.actor();
  kind = 'human';
  busy = false;
  private pressedOutside = false;
  private returnFocus = false;
  private readonly listeners = new AbortController();
  private exitAnimation?: Animation;
  private trigger = document.activeElement;
  ngOnDestroy() {
    this.listeners.abort();
    this.exitAnimation?.cancel();
    const panel = this.dialog().nativeElement;
    const restoreFocus = this.returnFocus || panel.contains(document.activeElement);
    if (restoreFocus && this.trigger instanceof HTMLElement && this.trigger.isConnected)
      this.trigger.focus({ preventScroll: true });
  }
  ngAfterViewInit() {
    const panel = this.dialog().nativeElement;
    const initial = panel.querySelector<HTMLElement>('[autofocus]') ?? panel;
    initial.focus({ preventScroll: true });
    const options = { capture: true, signal: this.listeners.signal };
    document.addEventListener(
      'pointerdown',
      (event) => {
        this.pressedOutside =
          event.isPrimary && event.button === 0 && !event.composedPath().includes(panel);
      },
      options,
    );
    // Close before the board handles the same click, including a click that opens another issue.
    document.addEventListener(
      'click',
      (event) => {
        if ((this.pressedOutside || event.detail === 0) && !event.composedPath().includes(panel)) {
          this.returnFocus = false;
          this.store.close();
        }
        this.pressedOutside = false;
      },
      options,
    );
    document.addEventListener(
      'keydown',
      (event) => {
        if (event.key === 'Escape' && !event.defaultPrevented) {
          event.preventDefault();
          this.dismiss();
        }
      },
      { signal: this.listeners.signal },
    );
  }
  dismiss() {
    if (this.exitAnimation) return;
    this.returnFocus = this.dialog().nativeElement.contains(document.activeElement);
    if (matchMedia('(prefers-reduced-motion: reduce)').matches) {
      this.store.close();
      return;
    }
    const panel = this.dialog().nativeElement;
    this.exitAnimation = panel.animate(
      [{ transform: getComputedStyle(panel).transform }, { transform: 'translateX(100%)' }],
      { duration: 160, easing: 'ease-in', fill: 'forwards' },
    );
    this.exitAnimation.onfinish = () => this.store.close();
  }
  async submit(action: () => Promise<unknown>) {
    if (this.busy) return;
    this.busy = true;
    try {
      await action();
    } finally {
      this.busy = false;
    }
  }
  create = async () => {
    if (
      await this.store.change('POST', 'items', {
        title: this.title,
        body: this.body,
        images: this.pictures,
        by: this.store.actor() || 'human',
        area: this.area,
        type: this.type,
        priority: this.priority ? Number(this.priority) : null,
      })
    ) {
      if (!this.listeners.signal.aborted) this.store.close();
    }
  };
  join = async () => {
    if ((await this.store.join(this.name.trim(), this.kind)) && !this.listeners.signal.aborted)
      this.store.close();
  };
  saveNote = async () => {
    const t = this.store.selected();
    if (
      t &&
      (await this.store.change('POST', 'items/' + t.id + '/notes', {
        text: this.note,
        images: this.notePictures,
        by: this.store.actor() || 'human',
      }))
    ) {
      this.note = '';
      this.notePictures = [];
    }
  };
  async claim() {
    const t = this.store.selected();
    if (!t) return;
    if (!this.store.joined()) {
      this.store.dialog.set('join');
      return;
    }
    await this.submit(() =>
      this.store.change('POST', 'team/' + (t.worker ? 'release' : 'claim'), {
        item: t.id,
        worker: this.store.actor(),
      }),
    );
  }
  changeStatus(event: Event) {
    const input = event.target as HTMLSelectElement,
      task = this.store.selected();
    if (task)
      void this.submit(async () => {
        const saved = await this.store.change('PATCH', 'items/' + task.id, { status: input.value });
        input.value = (saved && this.store.selected()?.status) || task.status;
      });
  }
}
