import type { User } from "@/src/context/UserContext";

export type OperationalRole = Exclude<User["role"], "Volontario">;
export const OPERATIONAL_ROLES: OperationalRole[] = ["Autista", "Capoturno", "Soccorritore"];

export const canCoverRole = (user: User, role: string) =>
  user.role !== "Volontario" && (
    user.role === role || !!user.secondary_roles?.some((secondary) => secondary === role)
  );
