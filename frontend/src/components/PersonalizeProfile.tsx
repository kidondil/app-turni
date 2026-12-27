import { useState } from "react";
import { ActivityIndicator, Alert, Modal, Platform, Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { LinearGradient } from "expo-linear-gradient";
import { Image } from "expo-image";
import { Ionicons } from "@expo/vector-icons";
import { apiErrorMessage } from "@/src/api";
import { colors, roleColor } from "@/src/theme";
import { chooseAvatarFile, removeAvatarFile } from "@/src/utils/avatarFile";
import { THEMES, type ThemeId, usePersonalization } from "@/src/utils/personalization";

type Props = {
  userId: string;
  name: string;
  role: string;
};

export default function PersonalizeProfile({ userId, name, role }: Props) {
  const { settings, ready, save, photo } = usePersonalization(userId);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [invalidPhoto, setInvalidPhoto] = useState<string>();
  const initials = name.trim().split(/\s+/).slice(0, 2).map((part) => part[0]).join("").toUpperCase();
  const close = () => { if (!busy) setOpen(false); };
  const update = async (action: "choose" | "remove" | ThemeId) => {
    if (!ready || busy) return;
    setBusy(true);
    try {
      if (action === "choose") {
        const avatar = await chooseAvatarFile();
        if (!avatar) return;
        try { await save({ ...settings, avatar }); }
        catch (error) { removeAvatarFile(avatar); throw error; }
        removeAvatarFile(settings.avatar);
      } else if (action === "remove") {
        await save({ ...settings, avatar: null });
        removeAvatarFile(settings.avatar);
      } else {
        await save({ ...settings, theme: action });
      }
    } catch (error) {
      Alert.alert("Personalizzazione", apiErrorMessage(error));
    } finally {
      setBusy(false);
    }
  };
  const avatar = (
    <View style={[styles.avatar, { backgroundColor: roleColor(role) }]}>
      {photo && invalidPhoto !== photo
        ? <Image source={{ uri: photo }} style={StyleSheet.absoluteFill} contentFit="cover" onError={() => setInvalidPhoto(photo)} />
        : <Text style={styles.initials}>{initials}</Text>}
    </View>
  );
  return (
    <>
      <Pressable style={styles.openButton} onPress={() => setOpen(true)} accessibilityRole="button"
        accessibilityLabel="Personalizza foto profilo e sfondo" testID="personalize-profile">
        {avatar}
        <View style={styles.badge}><Ionicons name="pencil" size={12} color={colors.textPrimary} /></View>
      </Pressable>
      <Modal visible={open} animationType="slide" onRequestClose={close}>
        <SafeAreaView style={styles.screen}>
          <ScrollView contentContainerStyle={styles.content}>
            <View style={styles.heading}>
              <Text style={styles.title}>Personalizza</Text>
              <Pressable onPress={close} disabled={busy} accessibilityRole="button" accessibilityLabel="Chiudi" style={styles.close}>
                <Ionicons name="close" size={25} color={colors.textPrimary} />
              </Pressable>
            </View>
            <Text style={styles.note}>{Platform.OS === "web"
              ? "Foto e sfondo restano in questa installazione o browser. Non sono visibili agli altri."
              : "Le modifiche valgono per questo profilo su questo telefono, anche offline."}</Text>
            <Text style={styles.label}>Foto profilo</Text>
            <View style={styles.photoRow}>
              {avatar}
              <View style={styles.photoActions}>
                <Pressable style={styles.button} onPress={() => void update("choose")} disabled={!ready || busy} accessibilityRole="button">
                  <Text style={styles.buttonText}>{settings.avatar ? "Cambia foto" : "Scegli una foto"}</Text>
                </Pressable>
                {!!settings.avatar && <Pressable style={styles.button} onPress={() => void update("remove")} disabled={!ready || busy} accessibilityRole="button">
                  <Text style={styles.buttonText}>Torna alle iniziali</Text>
                </Pressable>}
              </View>
            </View>
            <Text style={styles.label}>Sfondo di Oggi</Text>
            {Object.entries(THEMES).map(([id, theme]) => {
              const selected = id === settings.theme;
              return (
                <Pressable key={id} onPress={() => void update(id as ThemeId)} disabled={!ready || busy}
                  accessibilityRole="radio" accessibilityState={{ checked: selected }}
                  style={[styles.option, selected && { borderColor: colors.textPrimary }]}>
                  <LinearGradient colors={theme.colors} style={styles.swatch} />
                  <Text style={[styles.buttonText, { flex: 1 }]}>{theme.label}</Text>
                  {selected && <Ionicons name="checkmark-circle" size={21} color={colors.textPrimary} />}
                </Pressable>
              );
            })}
            {(!ready || busy) && <ActivityIndicator color={colors.textPrimary} />}
          </ScrollView>
        </SafeAreaView>
      </Modal>
    </>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.surface },
  content: { padding: 20, gap: 12 },
  heading: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  title: { fontSize: 24, fontWeight: "700", color: colors.textPrimary },
  label: { fontSize: 17, fontWeight: "700", color: colors.textPrimary, marginTop: 10 },
  note: { color: colors.textMuted, lineHeight: 20 },
  close: { padding: 10 },
  openButton: { width: 56, height: 56, borderRadius: 28 },
  avatar: { width: 56, height: 56, borderRadius: 28, overflow: "hidden", alignItems: "center", justifyContent: "center" },
  initials: { color: "#FFF", fontSize: 18, fontWeight: "700" },
  badge: { position: "absolute", bottom: -3, right: -3, padding: 4, borderRadius: 12, backgroundColor: colors.surface, borderWidth: 1, borderColor: colors.border },
  photoRow: { flexDirection: "row", gap: 14, alignItems: "center" },
  photoActions: { flex: 1, gap: 6 },
  button: { minHeight: 44, padding: 10, borderWidth: 1, borderColor: colors.border, borderRadius: 8, justifyContent: "center" },
  buttonText: { color: colors.textPrimary, fontWeight: "600" },
  option: { minHeight: 50, flexDirection: "row", alignItems: "center", gap: 12, padding: 8, borderWidth: 1, borderColor: colors.border, borderRadius: 8 },
  swatch: { width: 45, height: 32, borderRadius: 6, borderWidth: 1, borderColor: colors.border },
});
