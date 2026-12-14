# VM40 → Resolve: trocar a fala da câmera pelo áudio interno do VM40

`vm40_sync.py` acha no SSD os WAVs gravados dentro dos transmissores do VM40 e descobre qual WAV corresponde a cada arquivo de câmera da timeline. Mede o offset até a precisão de amostra e monta uma **cópia** da timeline com o VM40 em faixas novas. O áudio da câmera fica desativado, sem ser apagado.

Só precisa do `python3` do Mac. Não instala nada e não usa numpy, scipy nem ffmpeg. O áudio PCM das câmeras (MP4/MOV da Sony, `twos`/`in24`/`ipcm`/`sowt`/`fl32`) é lido direto. O ffmpeg ou o `afconvert` do macOS só entram para câmera com áudio AAC, e só se já estiverem instalados.

## Como rodar

Abra o Resolve no projeto e na timeline certos, com o SSD conectado. No Terminal, dentro desta pasta:

```bash
python3 vm40_sync.py preparar
```

Esse comando **só lê**. Ele faz os passos 1 a 4:

1. **SSD:** acha o volume em `/Volumes` e as pastas com "VM40" no nome. Lista cada WAV com duração, sample rate, canais, formato, horário BWF (data + TimeReference), iXML e transmissor provável. Também aponta duplicados e estéreo com canais diferentes (dois falantes num arquivo).
2. **Resolve:** conecta pela API e confere no README de scripting da versão instalada quais funções existem.
3. **Timeline:** lista cada clipe com o arquivo de origem, o in/out na origem, a posição e as faixas de áudio.
4. **Correspondência:** para cada arquivo de câmera, testa primeiro os WAVs da mesma gravação, ordenados pelo horário. A passada grosseira correlaciona envelopes a 20 Hz. O refino usa de 4 a 8 pontos com fala dos dois lados: primeiro a 1 kHz, depois a forma de onda a 48 kHz. Cada par sai com força do pico (z e r), deriva de relógio e concordância entre os pontos.

O resultado fica em `~/Movies/VM40_SINCRONIA/3_tabela.md`, com uma linha por arquivo de câmera, uma por clipe e a lista de **pendências**. **Me mande essa tabela antes de aplicar.**

Depois de conferir:

```bash
python3 vm40_sync.py aplicar --confirmo
```

O passo 5 duplica a timeline como "`<nome> - VM40`", importa os WAVs para o bin **VM40** e cria uma faixa de áudio por transmissor. Cada trecho é colocado com `AppendToTimeline` (startFrame, endFrame, recordFrame, trackIndex, mediaType=2). A primeira peça calibra como esta versão do Resolve conta os frames: endFrame inclusivo ou não, origem a partir do início do arquivo ou do timecode BWF.

O passo 6 desativa o áudio da câmera. Desativa a faixa inteira quando todos os clipes dela ganharam VM40; senão, desativa clipe por clipe. Música e clipes sem VM40 continuam ativos.

Em seguida roda sozinho a verificação (passos 7 e 8). Ela mede de novo, por correlação, a posição final do VM40 contra a câmera, confere os comprimentos e grava `5_relatorio.md`. Para repetir só a verificação:

```bash
python3 vm40_sync.py verificar
```

## Se o Terminal não conectar ao Resolve

O scripting pelo Terminal só existe no **Resolve Studio**, com *Preferences > System > General > External scripting using = Local* e o Resolve aberto. Sem isso, rode as etapas que falam com o Resolve pelo **Workspace > Console > Py3**, trocando o caminho:

```python
VM40_ARGS = "timeline"
exec(open("/caminho/vm40-sync/vm40_sync.py", encoding="utf-8").read())
```

Use `"timeline"`, depois `"aplicar --confirmo"` e por fim `"verificar"`. O inventário e a análise rodam no Terminal normalmente (`python3 vm40_sync.py inventario` e `python3 vm40_sync.py analisar`), porque não precisam do Resolve.

## Ajustes (quando houver dúvida)

Crie `~/Movies/VM40_SINCRONIA/config_vm40.json` só com o que precisar:

```json
{
  "tx": {"ARQUIVO_SEM_PADRAO.wav": "TX1"},
  "ignorar": ["/Volumes/.../teste.wav"],
  "aceitar": ["WAV_DE_BAIXA_CONFIANCA.wav"],
  "forcar": {"IGOR20261107_0891.MP4": ["VIDEO 3 - TX1.wav", "VIDEO 3 - TX2.wav"]},
  "deriva": "por-trecho",
  "saida_wav": "/Volumes/EXTREME SSD/pasta nova",
  "nome_timeline": "VIDEO 3 - VM40"
}
```

- `tx`: diz a qual transmissor pertence um WAV cujo nome não indica isso.
- `aceitar`: libera um par de confiança BAIXA que você conferiu.
- `forcar`: restringe os candidatos de uma câmera.
- `deriva: por-trecho`: corrige a deriva de relógio trecho a trecho. Nesse caso sai uma cópia recortada por trecho.

Depois de mudar a config, rode `python3 vm40_sync.py analisar` de novo.

## O que é criado, e onde

- Relatórios e JSON: `~/Movies/VM40_SINCRONIA/` (`1_inventario.json`, `2_timeline.json`, `3_plano.json`, `3_tabela.md`, `4_aplicado.json`, `5_relatorio.md`, `log.txt`).
- WAVs recortados, só quando o resto sub-frame passa de 5 ms ou quando é preciso separar um canal: numa pasta nova **ao lado** da pasta do VM40, `VM40 SINCRONIZADO - <timeline> - <data>`. Cada cópia começa na amostra exata que deixa os trechos no grid de frames e guarda o formato original (32 bits float continua 32 bits float). O arquivo `_origem_das_copias.json` registra de qual original e de qual amostra cada cópia saiu.
- No Resolve: a timeline "`<nome> - VM40`", o bin **VM40** e as faixas "VM40 TX…".

O script nunca apaga, move, renomeia nem reescreve arquivo do SSD (os originais só são abertos para leitura) e recusa gravar dentro da pasta original do VM40. A timeline original não é tocada: o `aplicar` confere que ela não mudou desde a análise e que a cópia ficou idêntica antes de mexer.

## Testes

`testes/teste_vm40_sync.py` gera uma gravação sintética e roda as etapas contra um Resolve simulado. Ela tem duas vozes, TX1 dividido em dois arquivos, TX2 começando depois e com o relógio 25 ppm adiantado, câmeras em MP4/MOV com PCM e AAC, vídeo com B-frames, uma câmera sem par, música em outra faixa e um J-cut. O teste confere offsets (erro abaixo de 0,03 ms), deriva medida (25 ppm), posição final, que nada foi alterado no "SSD" e que a timeline original ficou intacta. Ele roda nos dois modos possíveis da API (`--modo 0based` e `--modo tc`) e com `--por-trecho`. Para gerar a mídia de teste, ele precisa de ffmpeg e numpy.

## Limites

- **Nada disso foi executado num Resolve real.** A lógica foi testada contra o Resolve simulado, e a convenção de frames da API é calibrada na hora. Se uma chamada não existir na versão instalada, o script para e explica, e a timeline original continua intacta.
- O VM40 fica alinhado ao microfone da câmera, então herda o atraso do som até a câmera: cerca de 3 ms por metro. É bem menos que um frame.
- Nomes de transmissor são deduzidos de padrões como `TX1`, `TX2`, `MIC A` e `CH2`. Se os arquivos foram renomeados por vídeo sem isso, a tabela mostra a escolha e a config corrige.
