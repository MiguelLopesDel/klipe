# Klipe

Prepara clipes de vídeo para upload **manual** no Discord: abre um arquivo local
ou baixa uma URL (YouTube etc.), você marca início/fim, e ele gera MP4(s) prontos
para tocar direto no Discord — respeitando o limite de tamanho e dividindo clipes
longos em partes.

Roda **direto no sistema** (sem Flatpak): usa o `ffmpeg`/`ffprobe`/`yt-dlp` da
sua máquina.

## Instalar dependências (Arch)

```bash
sudo pacman -S gtk4 python-gobject \
               gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav \
               ffmpeg yt-dlp deno
```

- Os pacotes `gst-*` são o que o `Gtk.Video` usa para decodificar a pré-visualização.
- O `deno` é o runtime JS que o `yt-dlp` precisa para extrair vídeos do YouTube
  hoje em dia (sem ele, o download do YouTube falha ou vem incompleto).

## Rodar

Na raiz do repositório:

```bash
python main.py
# ou
./run.sh
```

Na primeira vez, se faltar alguma dependência o próprio Klipe avisa e oferece
instalar (via `pacman`). Para conferir a qualquer momento:

```bash
python deps.py
```

## Como usar

1. **Abrir arquivo…** ou colar uma URL e clicar **Baixar**.
   - Para baixar conteúdo **Premium / de membros / que você comprou**, marque
     **Usar minha conta (login do navegador)** e escolha o navegador onde você
     está logado. Para Chrome no Linux, informe em **Perfil/chaveiro** o perfil
     e o chaveiro corretos — por exemplo, `+gnomekeyring:Default`. Os cookies
     são lidos ao vivo (nada é salvo). Use com bom senso — automatizar download
     pode violar os termos do serviço.
2. Use os controles do player para navegar; clique **Marcar início** e **Marcar
   fim** nos pontos desejados (ou **Seleção inteira** para o vídeo todo).
3. Ajuste, se quiser: **Limite (MiB)** (padrão 10 = Discord grátis), **Nome base**,
   **Pasta de saída** (é lembrada entre sessões) e **Máxima qualidade**.
4. **Processar**. Acompanhe a barra de progresso; dá para **Cancelar** a qualquer
   momento.

## O que ele faz por baixo

- **Divide** a seleção em partes balanceadas de no máximo **6 min** cada.
- Codifica cada parte em **qualidade máxima primeiro** (H.264 + AAC, yuv420p,
  `+faststart`, MP4) — perfil que toca direto no Discord.
- Só **recomprime** (2-pass, mirando o tamanho, baixando a resolução por uma
  escada calibrada) as partes que passarem do limite. As que já cabem ficam na
  qualidade alta.
- **Nomeia** `nome_01.mp4`, `nome_02.mp4`, … e **nunca sobrescreve** (se já existir,
  vira `nome_01-1.mp4`).
- **Não** envia nada para o Discord — o upload é você quem faz.

## Uso headless (sem interface)

O núcleo funciona por linha de comando, útil para testar/roteirizar:

```bash
python pipeline.py probe   VIDEO.mp4
python pipeline.py process VIDEO.mp4 --start 30 --end 480 --out ./saida --name jogo
python pipeline.py download "https://youtu.be/..." --out ./baixados
python pipeline.py download "https://youtu.be/..." --cookies-from-browser firefox
python pipeline.py download "https://youtu.be/..." --cookies-from-browser "chrome+gnomekeyring:Default"
```
