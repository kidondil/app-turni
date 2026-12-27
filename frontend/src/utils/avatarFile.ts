// Profile customization is web-only in the PWA release.
export function avatarUri(_name: string | null): string | undefined { return undefined; }
export function removeAvatarFile(_name: string | null) {}
export async function chooseAvatarFile(): Promise<string | null> { return null; }
