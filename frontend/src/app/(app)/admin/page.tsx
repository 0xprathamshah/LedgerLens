"use client";

import { useState } from "react";
import { Plus, ShieldCheck } from "lucide-react";

import { PageHeader } from "@/components/app-shell";
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Field,
  Input,
  Notice,
  SectionTitle,
  Select,
  SkeletonTable,
  Table,
  Td,
  Th,
} from "@/components/ui";
import type { UserRole } from "@/lib/api";
import { formatDateTime, formatRelative, humanise } from "@/lib/format";
import {
  useAudit,
  useCreateUser,
  useMe,
  useRevokeUser,
  useUpdateUser,
  useUsers,
} from "@/lib/hooks";

const ROLES: UserRole[] = ["viewer", "approver", "admin"];

export default function AdminPage() {
  const { data: me } = useMe();
  const users = useUsers();
  const audit = useAudit({ limit: 50 });

  if (!me?.is_admin) {
    return (
      <>
        <PageHeader title="Admin" />
        <Notice tone="warn" title="Administrators only">
          Your role is <strong>{me?.role ?? "unknown"}</strong>. The API enforces this
          independently, so this is not simply a hidden page.
        </Notice>
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="Admin"
        description="Access control and the audit trail."
      />

      <section className="mb-8">
        <SectionTitle>Users</SectionTitle>
        <Notice tone="info">
          Registration is closed at the identity provider — <code>allow_sign_up</code> is false in
          the Neon Auth project. An account is created in the Neon Console (Auth → Users), then
          granted LedgerLens access here by its auth user ID. Signing in is not access.
        </Notice>

        <div className="mt-4">
          <CreateUser />
        </div>

        <div className="mt-4">
          {users.isLoading ? (
            <SkeletonTable rows={3} cols={4} />
          ) : users.error ? (
            <ErrorState error={users.error} />
          ) : !users.data?.length ? (
            <EmptyState title="No users provisioned yet" />
          ) : (
            <Table>
              <thead>
                <tr>
                  <Th>User</Th>
                  <Th>Auth ID</Th>
                  <Th>Role</Th>
                  <Th>Active</Th>
                  <Th align="right">Last seen</Th>
                  <Th />
                </tr>
              </thead>
              <tbody>
                {users.data.map((user) => (
                  <UserRow key={user.id} user={user} isSelf={user.auth_user_id === me.auth_user_id} />
                ))}
              </tbody>
            </Table>
          )}
        </div>
      </section>

      <section>
        <SectionTitle>Audit trail</SectionTitle>
        {audit.isLoading ? (
          <SkeletonTable rows={3} cols={4} />
        ) : audit.error ? (
          <ErrorState error={audit.error} />
        ) : !audit.data?.length ? (
          <EmptyState title="Nothing recorded yet" icon={<ShieldCheck className="h-5 w-5" />}>
            Every state transition and human decision lands here.
          </EmptyState>
        ) : (
          <Table>
            <thead>
              <tr>
                <Th>When</Th>
                <Th>Actor</Th>
                <Th>Action</Th>
                <Th>Entity</Th>
              </tr>
            </thead>
            <tbody>
              {audit.data.map((entry) => (
                <tr key={entry.id} className="hover:bg-raised">
                  <Td className="text-xs whitespace-nowrap text-ink-muted">
                    {formatDateTime(entry.at)}
                  </Td>
                  <Td className="max-w-48 truncate font-mono text-xs">{entry.actor ?? "system"}</Td>
                  <Td>
                    <Badge tone="neutral">{entry.action}</Badge>
                  </Td>
                  <Td className="text-xs text-ink-muted">
                    {entry.entity_type ?? "—"}
                    {entry.entity_id && (
                      <span className="ml-1 font-mono text-ink-faint">
                        {entry.entity_id.slice(0, 8)}
                      </span>
                    )}
                  </Td>
                </tr>
              ))}
            </tbody>
          </Table>
        )}
      </section>
    </>
  );
}

function CreateUser() {
  const create = useCreateUser();
  const [open, setOpen] = useState(false);
  const [authUserId, setAuthUserId] = useState("");
  const [email, setEmail] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [role, setRole] = useState<UserRole>("viewer");

  if (!open) {
    return (
      <Button variant="secondary" onClick={() => setOpen(true)}>
        <Plus className="h-4 w-4" />
        Grant access
      </Button>
    );
  }

  return (
    <Card>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field
          label="Auth user ID"
          hint="The `sub` claim from Neon Auth — copy it from the Neon Console."
        >
          <Input value={authUserId} onChange={(e) => setAuthUserId(e.target.value)} autoFocus />
        </Field>
        <Field label="Email">
          <Input value={email} onChange={(e) => setEmail(e.target.value)} type="email" />
        </Field>
        <Field label="Display name">
          <Input value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
        </Field>
        <Field label="Role">
          <Select value={role} onChange={(e) => setRole(e.target.value as UserRole)}>
            {ROLES.map((value) => (
              <option key={value} value={value}>
                {humanise(value)}
              </option>
            ))}
          </Select>
        </Field>
      </div>

      {create.error && (
        <div className="mt-3">
          <ErrorState error={create.error} />
        </div>
      )}

      <div className="mt-4 flex gap-2">
        <Button
          variant="primary"
          pending={create.isPending}
          disabled={!authUserId.trim()}
          onClick={() =>
            create.mutate(
              {
                auth_user_id: authUserId.trim(),
                email: email.trim() || undefined,
                display_name: displayName.trim() || undefined,
                role,
              },
              {
                onSuccess: () => {
                  setOpen(false);
                  setAuthUserId("");
                  setEmail("");
                  setDisplayName("");
                  setRole("viewer");
                },
              },
            )
          }
        >
          Grant access
        </Button>
        <Button variant="ghost" onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
    </Card>
  );
}

function UserRow({
  user,
  isSelf,
}: {
  user: import("@/lib/api").UserProfile;
  isSelf: boolean;
}) {
  const update = useUpdateUser();
  const revoke = useRevokeUser();
  const [confirming, setConfirming] = useState(false);

  return (
    <tr className="hover:bg-raised">
      <Td>
        <div className="font-medium">{user.display_name ?? user.email ?? "—"}</div>
        {user.email && user.display_name && (
          <div className="text-xs text-ink-faint">{user.email}</div>
        )}
        {isSelf && <Badge tone="accent" className="mt-1">you</Badge>}
      </Td>
      <Td className="max-w-40 truncate font-mono text-xs">{user.auth_user_id}</Td>
      <Td>
        <Select
          value={user.role}
          className="w-32 py-1 text-xs"
          onChange={(e) =>
            update.mutate({ id: user.id, body: { role: e.target.value as UserRole } })
          }
        >
          {ROLES.map((role) => (
            <option key={role} value={role}>
              {humanise(role)}
            </option>
          ))}
        </Select>
      </Td>
      <Td>
        <Badge tone={user.is_active ? "ok" : "neutral"}>
          {user.is_active ? "active" : "revoked"}
        </Badge>
      </Td>
      <Td align="right" className="text-xs whitespace-nowrap text-ink-muted">
        {user.last_seen_at ? formatRelative(user.last_seen_at) : "never"}
      </Td>
      <Td align="right">
        {user.is_active ? (
          confirming ? (
            <div className="flex justify-end gap-1">
              <Button
                size="sm"
                variant="danger"
                pending={revoke.isPending}
                onClick={() => revoke.mutate(user.id, { onSuccess: () => setConfirming(false) })}
              >
                Confirm
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirming(false)}>
                Cancel
              </Button>
            </div>
          ) : (
            // The backend refuses to revoke the last admin — this button can
            // fail on purpose, and its error is the useful message.
            <Button size="sm" variant="ghost" onClick={() => setConfirming(true)}>
              Revoke
            </Button>
          )
        ) : (
          <Button
            size="sm"
            variant="ghost"
            pending={update.isPending}
            onClick={() => update.mutate({ id: user.id, body: { is_active: true } })}
          >
            Restore
          </Button>
        )}
        {(revoke.error || update.error) && (
          <div className="mt-1 max-w-56 text-right text-xs text-danger">
            {(revoke.error ?? update.error)?.message}
          </div>
        )}
      </Td>
    </tr>
  );
}
