import React from 'react';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import PostEditor from '../PostEditor';
import type { RunDetail, DraftPost, PlatformType } from '../../types';
import { useAppStore } from '../../store';

const makeDraft = (platform: PlatformType, content: string): DraftPost => ({
  id: `draft-${platform}`,
  run_id: 'run-1',
  platform,
  generated_content: content,
  edited_content: null,
  final_content: content,
  image_url: null,
  prompt_version: 'v1',
  validation_errors: null,
  approved_at: null,
});

const mockRun: RunDetail = {
  id: 'run-1',
  status: 'awaiting_review',
  triggered_by: 'manual',
  property_url: 'https://dprealestate.es/test-OMS',
  property_title: null,
  error_message: null,
  created_at: new Date().toISOString(),
  updated_at: new Date().toISOString(),
  completed_at: null,
  events: [],
  draft_posts: [
    makeDraft('facebook', 'A'.repeat(350)),
    makeDraft('instagram', 'B'.repeat(250)),
    makeDraft('linkedin', 'C'.repeat(450)),
  ],
};

const { approve, schedule } = vi.hoisted(() => ({ approve: vi.fn(), schedule: vi.fn() }));

vi.mock('../../hooks/useRuns', () => ({
  useApproveRun:  () => ({ mutateAsync: approve, isPending: false }),
  useScheduleRun: () => ({ mutateAsync: schedule, isPending: false }),
  useRejectRun:  () => ({ mutateAsync: vi.fn().mockResolvedValue({}), isPending: false }),
}));

function wrapper({ children }: { children: React.ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  vi.clearAllMocks();
  approve.mockResolvedValue({});
  schedule.mockResolvedValue({});
  // Zustand store is a module-level singleton; reset per-run state so tests
  // don't leak platform selections / edit buffers into each other.
  useAppStore.setState({
    selectedRunId: null,
    editBuffers: {},
    platformSelections: {},
    toasts: [],
  });
});

// The platform label appears in both the tab button AND the active-tab header in
// the edit panel, so plain getByText('Facebook') is ambiguous. The tab itself is
// the only *button* element with that accessible name — use it for navigation.
const tab = (name: 'Facebook' | 'Instagram' | 'LinkedIn') =>
  screen.getByRole('button', { name });

describe('PostEditor', () => {
  it('renders three platform tabs', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    expect(tab('Facebook')).toBeInTheDocument();
    expect(tab('Instagram')).toBeInTheDocument();
    expect(tab('LinkedIn')).toBeInTheDocument();
  });

  it('defaults to Facebook tab and shows its character count', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    expect(screen.getByText(/350\s*\/\s*400–1200/)).toBeInTheDocument();
  });

  it('switches to Instagram tab and shows correct character count', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    fireEvent.click(tab('Instagram'));
    expect(screen.getByText(/250\s*\/\s*400–1200/)).toBeInTheDocument();
  });

  it('switches to LinkedIn tab and shows correct character count', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    fireEvent.click(tab('LinkedIn'));
    expect(screen.getByText(/450\s*\/\s*400–1200/)).toBeInTheDocument();
  });

  it('updates character count when user types', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    const textarea = screen.getByRole('textbox');
    fireEvent.change(textarea, { target: { value: 'X'.repeat(400) } });
    expect(screen.getByText(/400\s*\/\s*400–1200/)).toBeInTheDocument();
  });

  it('shows reject confirmation dialog on Reject click', async () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    fireEvent.click(screen.getByText('Reject'));
    await waitFor(() =>
      expect(screen.getByText(/Reject this run\?/)).toBeInTheDocument(),
    );
    expect(screen.getByText('Confirm reject')).toBeInTheDocument();
  });

  it('closes reject dialog on Cancel', async () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    fireEvent.click(screen.getByText('Reject'));
    await waitFor(() => screen.getByText('Confirm reject'));
    fireEvent.click(screen.getByText('Cancel'));
    await waitFor(() =>
      expect(screen.queryByText('Confirm reject')).not.toBeInTheDocument(),
    );
  });

  it('shows validation warnings when present', () => {
    const runWithWarnings: RunDetail = {
      ...mockRun,
      draft_posts: [
        {
          ...makeDraft('facebook', 'A'.repeat(350)),
          validation_errors: { length: 'Post too short' },
        },
        makeDraft('instagram', 'B'.repeat(250)),
        makeDraft('linkedin', 'C'.repeat(450)),
      ],
    };
    render(<PostEditor run={runWithWarnings} />, { wrapper });
    expect(screen.getByText('Post too short')).toBeInTheDocument();
  });

  it('disables approve button when no platforms are selected', () => {
    // Only the active tab's include/skip checkbox is rendered at any time, so
    // to deselect all three we have to switch tabs and toggle each in turn.
    render(<PostEditor run={mockRun} />, { wrapper });

    // Facebook is the default active tab.
    fireEvent.click(screen.getByRole('checkbox'));

    fireEvent.click(tab('Instagram'));
    fireEvent.click(screen.getByRole('checkbox'));

    fireEvent.click(tab('LinkedIn'));
    fireEvent.click(screen.getByRole('checkbox'));

    expect(screen.getByRole('button', { name: 'Approve & Publish' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Approve & Schedule' })).toBeDisabled();
  });

  // Long enough to pass the 400–1200 character check on every platform.
  const readyRun: RunDetail = {
    ...mockRun,
    draft_posts: [
      makeDraft('facebook', 'A'.repeat(450)),
      makeDraft('instagram', 'B'.repeat(450)),
      makeDraft('linkedin', 'C'.repeat(450)),
    ],
  };

  it('schedules all posts on Approve & Schedule', async () => {
    render(<PostEditor run={readyRun} />, { wrapper });
    fireEvent.click(screen.getByRole('button', { name: 'Approve & Schedule' }));
    await waitFor(() =>
      expect(schedule).toHaveBeenCalledWith({
        id: 'run-1',
        posts: {
          facebook: 'A'.repeat(450),
          instagram: 'B'.repeat(450),
          linkedin: 'C'.repeat(450),
        },
      }),
    );
    expect(approve).not.toHaveBeenCalled();
  });

  it.each([
    ['Approve & Publish', approve],
    ['Approve & Schedule', schedule],
  ])('sends an empty post for an unticked platform on %s', async (label, mutation) => {
    render(<PostEditor run={readyRun} />, { wrapper });
    fireEvent.click(tab('Instagram'));
    fireEvent.click(screen.getByRole('checkbox'));
    // The publish button gains a "(2)" suffix when a platform is left out.
    fireEvent.click(screen.getByRole('button', { name: new RegExp(`^${label}`) }));
    await waitFor(() => expect(mutation).toHaveBeenCalledTimes(1));
    expect(mutation.mock.calls[0][0].posts).toEqual({
      facebook: 'A'.repeat(450),
      instagram: '',
      linkedin: 'C'.repeat(450),
    });
  });

  it('does not schedule a post that is too short', () => {
    render(<PostEditor run={mockRun} />, { wrapper });
    fireEvent.click(screen.getByRole('button', { name: 'Approve & Schedule' }));
    expect(schedule).not.toHaveBeenCalled();
  });
});
