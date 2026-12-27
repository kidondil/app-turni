const maxPhotoSize = 8 * 1024 * 1024;
const maxAvatarSide = 256;
const maxAvatarLength = 192 * 1024;
const jpegData = /^data:image\/jpeg;base64,[A-Za-z0-9+/]+={0,2}$/;

export function avatarUri(value: string | null) {
  return value && value.length <= maxAvatarLength && jpegData.test(value) ? value : undefined;
}

// The web photo is stored in the account's preference itself, not as a separate file.
export function removeAvatarFile(_name: string | null) {}

function pickPhoto(): Promise<File | null> {
  return new Promise((resolve) => {
    const input = document.createElement("input");
    input.type = "file";
    input.accept = "image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp";
    input.hidden = true;
    const finish = (file: File | null) => {
      input.remove();
      resolve(file);
    };
    input.addEventListener("change", () => finish(input.files?.[0] ?? null), { once: true });
    input.addEventListener("cancel", () => finish(null), { once: true });
    document.body.appendChild(input);
    try { input.click(); }
    catch (error) { input.remove(); throw error; }
  });
}

export async function chooseAvatarFile(): Promise<string | null> {
  if (typeof document === "undefined") return null;
  const file = await pickPhoto();
  if (!file) return null;
  if (file.size > maxPhotoSize) throw new Error("Scegli una foto da massimo 8 MB.");
  const bytes = new Uint8Array(await file.slice(0, 12).arrayBuffer());
  const has = (offset: number, ...values: number[]) => values.every((value, i) => bytes[offset + i] === value);
  const mime = has(0, 255, 216, 255) ? "image/jpeg"
    : has(0, 137, 80, 78, 71, 13, 10, 26, 10) ? "image/png"
    : has(0, 82, 73, 70, 70) && has(8, 87, 69, 66, 80) ? "image/webp" : null;
  if (!mime) throw new Error("Scegli una foto JPG, PNG o WebP.");

  const url = URL.createObjectURL(new Blob([file], { type: mime }));
  try {
    const image = new Image();
    await new Promise<void>((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error("Non è stato possibile aprire questa foto."));
      image.src = url;
    });
    const side = Math.min(image.naturalWidth, image.naturalHeight);
    if (!side) throw new Error("Non è stato possibile aprire questa foto.");
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = Math.min(side, maxAvatarSide);
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Non è stato possibile preparare la foto.");
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(image, (image.naturalWidth - side) / 2, (image.naturalHeight - side) / 2,
      side, side, 0, 0, canvas.width, canvas.height);
    const avatar = canvas.toDataURL("image/jpeg", 0.8);
    if (!avatarUri(avatar)) throw new Error("Non è stato possibile preparare la foto.");
    return avatar;
  } finally {
    URL.revokeObjectURL(url);
  }
}
