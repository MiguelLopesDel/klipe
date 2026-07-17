# Spike de empacotamento — WF-0014

App **descartável** (não é o produto) para executar o protocolo de validação de empacotamento do ticket **WF-0014** num Arch limpo. Ele exercita exatamente os pontos sensíveis do sandbox: portais de I/O, rede + `yt-dlp`, orquestração de `ffmpeg` por subprocesso, `ffmpeg -buildconf` e prévia in-app (playback/áudio/GPU).

> **Não testei o build** (feito no Debian, sem flatpak/Arch). Os manifestos são best-effort: onde há `sha256: TODO`, o `flatpak-builder` imprime o valor correto na primeira execução — cole-o e rode de novo. Espere 1–2 iterações. Isso é normal para um spike.

Stack do spike: **Python + GTK4 (PyGObject)**, escolhida por ser rápida e amigável a Flatpak — é tentativa, o WF-0007 decide a stack final.

## Arquivos
- `recortes_spike.py` — o app mínimo.
- `org.example.RecortesSpike.yaml` — manifesto Flatpak (canal principal).
- `org.example.RecortesSpike.desktop` / `.metainfo.xml` — integração desktop.
- `build-appimage.sh` — receita AppImage (fallback secundário).

## Flatpak (canal principal)

Numa **VM/máquina Arch limpa** (GNOME ou KDE, sessão Wayland):

```bash
sudo pacman -S flatpak flatpak-builder
reboot   # recomendado após instalar o flatpak pela 1ª vez
flatpak remote-add --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakref
flatpak install flathub org.gnome.Platform//47 org.gnome.Sdk//47 org.freedesktop.Platform.ffmpeg-full//24.08
# na pasta spike/:
flatpak-builder --user --install --force-clean build-dir org.example.RecortesSpike.yaml
flatpak run org.example.RecortesSpike
```

## AppImage (fallback)

```bash
sudo pacman -S gtk4 python-gobject gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav ffmpeg yt-dlp fuse2
# appimagetool via AUR: appimagetool-bin
./build-appimage.sh
```

## Mapeamento ao protocolo (seção 3 de `../docs/research/packaging-validation-arch.md`)

| Passo do protocolo | Como o spike valida |
|---|---|
| 1. Instalação por `.flatpakref` / passos e senhas | Aqui usamos `flatpak-builder --install` (build local). Para o teste real de `.flatpakref`, exporte um repo (`flatpak build-export`) e gere o `.flatpakref` — conte passos/senhas/reboots. |
| 2. Portais de I/O sem `--filesystem=home` | "Abrir arquivo (portal)" e "Pasta de saída (portal)"; confirme que só o arquivo/pasta escolhidos ficam acessíveis. |
| 3. Sandbox: prévia + áudio + GPU + ffmpeg sem `home`/`host` | Prévia toca no `Gtk.Video`; "Recortar 0–5 s" roda `ffmpeg` dentro do sandbox. |
| 4. FFmpeg empacotado: `-version`/`-buildconf`, H.264/AAC, licença | Botão "ffmpeg -buildconf"; registre a saída para o dossiê/SBOM. |
| 5. Extractor: `yt-dlp`(+`yt-dlp-ejs`+deno), update por revisão, rollback | "Baixar (yt-dlp)". `yt-dlp-ejs` está marcado como TODO no manifesto — adicione para cobertura completa do YouTube. |
| 6. Tamanhos: 1º download, delta de update, espaço instalado | `flatpak info org.example.RecortesSpike`; meça antes/depois de um bump só do `yt-dlp`. |
| 7. Ciclo de vida: cancelar durante trabalho; update não troca app ativo | (o app é mínimo; observe o comportamento do runtime) |
| 8. AppImage com/sem `fuse2`, menu, assinatura | `build-appimage.sh` imprime os dois comandos de execução. |
| 9. Licença/SBOM | A partir do `-buildconf` e das versões fixadas dos módulos. |

## Depois

Registre os resultados e me devolva — eu fecho o **WF-0014** com as restrições finais ao empacotamento, o que destrava a escolha de stack (**WF-0007**). Este spike é throwaway: descarte-o quando o WF-0014 fechar.
