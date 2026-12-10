# 🕵️‍♂️ WhatsApp Forensic SQLite & Media Workstation

**Criador / Autor:** **Rafael Brown**  
**Finalidade:** Estação de Trabalho de Perícia Digital, Ciência de Dados e Investigação Forense Multiplataforma (**iOS** e **Android**) para análise, auditoria de cadeia de custódia, inteligência temporal, detecção de alterações/exclusões e geração de laudos periciais sobre extrações do WhatsApp (`.sqlite` / `.db` e pastas de mídia).

---

## 📂 Organização das Pastas (Aplicação Separada dos Dados)

O projeto está organizado em uma pasta própria (`whatsapp_forensic_workstation/`), totalmente separada dos arquivos de evidência/dados:

```text
resources/                                      # 📦 Pasta de Dados / Evidências do Caso
├── Media/                                      # Pasta de mídias e bancos SQLite (iOS ou Android)
├── run.bat                                     # 🪟 Atalho de inicialização rápida no Windows (duplo clique)
├── run.sh                                      # 🐧 Atalho de inicialização rápida no Linux / macOS
│
└── whatsapp_forensic_workstation/              # 🕵️‍♂️ Pasta Exclusiva da Aplicação / Sistema Pericial
    ├── app.py                                  # Backend FastAPI, Motor Forense, Ciência de Dados e GUI Nativa
    ├── static/
    │   └── index.html                          # Interface Web DFIR (Modern Dark, Gráficos, Laudo, Buscas)
    ├── run.bat                                 # 🪟 Inicializador Windows (cria .venv_win e instala dependências)
    ├── run.ps1                                 # 🪟 Inicializador Windows PowerShell
    ├── run.sh                                  # 🐧 Inicializador Linux / macOS
    ├── requirements.txt                        # Dependências Python (FastAPI, Uvicorn, Pydantic, Pillow)
    ├── README.md                               # Documentação completa do projeto
    ├── .venv/                                  # Ambiente virtual Python (Linux / macOS)
    └── .venv_win/                              # Ambiente virtual Python isolado (criado automaticamente no Windows)
```

> **Detecção Automática da Pasta de Dados:** Ao executar `run.bat` (Windows) ou `./run.sh` (Linux/macOS), o sistema detecta automaticamente que está dentro da subpasta da aplicação e localiza os bancos `.sqlite`/`.db` e a pasta `Media/` no diretório pai (`../`) ou em subpastas de dados (`Media/`, `dados/`, `data/`, `evidencias/`, `extracao/`).
> **Compatibilidade Multi-SO (Windows & Linux na mesma pasta):** O ambiente virtual do Windows é criado separadamente em `.venv_win/` enquanto o do Linux permanece em `.venv/`, permitindo copiar ou compartilhar a mesma pasta entre Windows, WSL e Linux sem conflitos.

---

## 📋 Visão Geral e Arquitetura

O **WhatsApp Forensic SQLite & Media Workstation** é uma estação de trabalho pericial local desenvolvida em **Python + FastAPI** com seletor inicial em **Tkinter / GTK Nativo** e interface investigativa em **HTML5/JS (`localhost`)**, projetada para atender aos padrões de **perícia digital (DFIR) e cadeia de custódia** tanto em extrações **Apple iOS (iPhone)** quanto **Google Android**.

### 📱 Plataformas Suportadas Automaticamente (iOS & Android)
- **🍎 Apple iOS (`ChatStorage.sqlite` + `Contacts.sqlite`)**:
  - Suporte nativo ao schema CoreData (`ZWAMESSAGE`, `ZWAMEDIAITEM`, `ZWACHATSESSION`, `ZWAGROUPMEMBER`, `ZWAPROFILEPUSHNAME`, `Z_METADATA`, `Z_PRIMARYKEY`, `ZWACONTACT`, `ZWAPHONE`, `ZWASTATUS`) e timestamps Apple CoreData (`01/01/2001 00:00:00 UTC`, offset `+978307200s`, com detecção de timestamps truncados).
- **🤖 Google Android (`msgstore.db` + `wa.db`)**:
  - **Schema Moderno Normalizado**: Suporte nativo às tabelas `message`, `chat`, `jid`, `message_media`, `message_location`, `message_vcard`, `group_participant_user`, `props` e `sqlite_sequence`.
  - **Schema Clássico / Legado**: Suporte nativo às tabelas `messages`, `chat_list` e `group_participants`.
  - **Contatos Android (`wa.db`)**: Leitura automática da tabela `wa_contacts` (`jid`, `display_name`, `given_name`, `wa_name`, `number`, `status`).
  - **Validação Forense do `file_hash` / `media_hash` (Base64 SHA-256)**: Decodifica o hash SHA-256 em Base64 gravado pelo próprio WhatsApp Android no banco SQLite e o confronta com o hash SHA-256 real do arquivo físico na pasta `Media/`.

### 🔒 Garantias Forenses e Performance Técnica
- **Leitura Estritamente Read-Only (`mode=ro`)**: Todas as conexões aos bancos SQLite são abertas via URI `file:...?mode=ro` com `PRAGMA query_only=ON` e `PRAGMA temp_store=MEMORY` (e fallback `immutable=1` para mídias montadas somente leitura). No Android, a camada de compatibilidade cria `TEMP VIEW`s exclusivamente em memória RAM, sem jamais tocar no arquivo de evidência.
- **Hashes Criptográficos (`SHA-256` e `MD5`)**: Calcula os hashes `SHA-256` e `MD5` diretamente dos bytes brutos dos bancos SQLite (incluindo arquivos auxiliares `-wal`, `-shm` e `-journal` quando existentes) e de todos os arquivos físicos da pasta `Media/`.
- **Motor de Busca Insensível a Acentos (Unicode NFD) e Cache em Duas Fases**: Buscas por palavras com ou sem acentuação (`"joao"` ou `"joão"`, `"transferencia"` ou `"transferência"`) encontram todas as ocorrências em milissegundos graças à normalização Unicode NFD e ao cache em memória (`query_cache`).
- **Interface DFIR Modern Dark (Inspirada em Magnet AXIOM & Cellebrite Inseyets)**: Painel investigativo de alto contraste com paleta *Slate/Obsidian*, cabeçalhos translúcidos (*glassmorphism*), tipografia monoespaçada `tabular-nums`, atalhos de teclado (`Ctrl+K` para busca rápida, `Esc` para fechar janelas), reprodução exclusiva de áudio/vídeo e cancelamento automático de requisições pendentes (`AbortController`).

---

## 🚀 Como Iniciar a Ferramenta

### 🪟 No Windows (Windows 10 / 11)
**Pré-requisito:** [Python 3.9 ou superior](https://www.python.org/downloads/windows/) instalado (durante a instalação, marque **"Add python.exe to PATH"**).

1. **Pelo Explorador de Arquivos (Mais Fácil)**:
   - Dê **duplo clique** em **`run.bat`** (na pasta raiz ou dentro de `whatsapp_forensic_workstation\run.bat`).
   - Na **primeira execução**, o script cria automaticamente o ambiente `.venv_win\` e instala todas as dependências (`FastAPI`, `Uvicorn`, `Pydantic`, `Pillow`). Nas execuções seguintes a abertura é imediata.
2. **Pelo Prompt de Comando (CMD) ou PowerShell**:
   ```bat
   cd whatsapp_forensic_workstation
   run.bat
   ```
   *(Ou no PowerShell: `.\run.ps1`)*
3. **Opções de linha de comando no Windows**:
   ```bat
   run.bat --no-gui
   run.bat --no-gui --dir "C:\Caminho\Para\Caso" --port 8080
   ```

### 🐧 No Linux / macOS
```bash
cd whatsapp_forensic_workstation
./run.sh
```
*(Ou diretamente da pasta raiz: `./run.sh`)*

- **Com Janela Seletora Inicial (Padrão)**:
  Abre a janela gráfica com os caminhos dos bancos e da pasta `Media/` já preenchidos. Clique em **Iniciar Servidor Localhost** para abrir automaticamente `http://127.0.0.1:8000`.
- **Iniciar Direto no Terminal (Sem Janela Gráfica)**:
  ```bash
  ./run.sh --no-gui
  ```
- **Escolher outra pasta de caso ou outra porta**:
  ```bash
  ./run.sh --no-gui --dir /caminho/para/outro/caso --port 8080
  ```

---

## 🛠️ Módulos Periciais na Interface Web (`http://127.0.0.1:8000`)

### 🛡️ Painel Superior (3 Módulos de Auditoria e Inteligência)

1. **`📊 Ciência de Dados & Estatísticas` (Inteligência Temporal — Quando e Para Quem)**:
   - Permite alternar o filtro de direção entre **`📤 Apenas Enviadas pelo Titular (Para Quem Enviei)`**, **`🔄 Todas (Enviadas + Recebidas)`** e **`📥 Apenas Recebidas`**, além de isolar qualquer conversa/interlocutor específico:
     - **Estatística Descritiva Diária**: Média (`μ`), Mediana (`P50`), Desvio Padrão (`σ`), Percentis (`P25`, `P75`, `P95`), densidade de dias ativos, média de caracteres por mensagem e **tempo mediano de resposta (latência conversacional)**.
     - **Matriz "Para Quem e Quando" (Destinatários × Linha do Tempo)**: Cruza os principais interlocutores com o período de vínculo (`1ª` → `Última` mensagem), o **mês de pico**, o **dia exato de pico**, o **turno preferencial** e o tempo mediano de resposta, com botão **`💬 Abrir Chat`**.
     - **Série Temporal Mensal (`MM/AAAA`)**: Gráfico cronológico de barras empilhadas (`Enviadas` vs `Recebidas`) exibindo ao lado de cada mês os **principais destinatários daquele mês**.
     - **Detecção de Anomalias Diárias (Outliers Z-Score)**: Identifica os dias com explosão atípica de mensagens (`+X.XXσ` acima da média) e mostra **para quem** foram enviadas naquela data.
     - **Padrão de Vida (Pattern-of-Life)**: Distribuição pelas 24 horas do dia (`00h–23h`), análise por 4 turnos (`Madrugada`, `Manhã`, `Tarde`, `Noite`) e **Matriz Heatmap 7×24 (Dia da Semana × Hora do Dia)**.

2. **`🚨 Detector de Alteração / Exclusão` (5 Camadas de Auditoria Técnica)**:
   - **Verificação Live Baseline (`SHA-256`)**: Re-calcula os hashes de todos os arquivos no disco em tempo real e alerta imediatamente se qualquer banco SQLite ou mídia tiver sido modificado, substituído, apagado ou adicionado.
   - **Auditoria do Cabeçalho Binário SQLite (Primeiros 100 Bytes)**: Inspeciona `File Change Counter`, `Version-Valid-For`, `Freelist Pages`, versão da engine SQLite que gravou o arquivo e `PRAGMA integrity_check`.
   - **Identificador de Registros Apagados (`Z_PRIMARYKEY` no iOS / `sqlite_sequence` & `_id` no Android)**: Cruza o maior ID já gerado pelo WhatsApp (`Z_MAX` ou `seq`) com os registros remanescentes em cada tabela, revelando exatamente quantas mensagens, mídias e conversas foram apagadas antes da extração e listando os maiores intervalos de IDs deletados com atalho para abrir o contexto na conversa.
   - **Divergências Físicas de Mídia**: Detecta arquivos cujo tamanho em bytes (`ZFILESIZE` / `file_size`), resolução em pixels ou hash `file_hash` (Base64 SHA-256 no Android) divergem do arquivo real na pasta `Media/`.
   - **Anomalias de Timestamp e Manipulação Pós-Extração**: Identifica timestamps truncados por scripts externos/anonimizadores e verifica inversões cronológicas entre a ordem de inserção (`ZSORT` / `_id`) e o horário da mensagem (`ZMESSAGEDATE` / `timestamp`).

3. **`🛡️ Cadeia de Custódia & Laudo`**:
   - Exibe os hashes `SHA-256` e `MD5` dos bancos (`ChatStorage.sqlite`/`Contacts.sqlite` ou `msgstore.db`/`wa.db`), os metadados internos da plataforma detectada, os limites temporais da extração e todas as evidências marcadas pelo perito.
   - Permite gerar o **Laudo Técnico Pericial (HTML/PDF para impressão)** ou exportar o **JSON Forense**.

---

### 🧭 As 7 Abas Especializadas da Barra Lateral

1. **💬 Conversas**:
   - Lista todos os chats ordenados pela data da última mensagem, com busca instantânea insensível a acentos e filtros rápidos **🎵🖼️ Com Mídia no Disco** e **👥 Apenas Grupos**.
   - Na barra superior da conversa aberta há atalhos para **📊 Ciência de Dados** e **🏆 Ranking do Chat**.
   - Cada balão de mensagem possui os botões **`⭐ Evidência`** (marca para o Laudo Pericial) e **`🔬 SQLite Bruto`** (inspeciona todas as colunas originais da linha no banco SQLite).

2. **🔍 Texto (Busca Global)**:
   - Pesquisa palavras-chave, frases, nomes ou valores em todas as mensagens do banco (ignorando acentos automaticamente).
   - Ao clicar em um resultado, a conversa abre exatamente na mensagem correspondente com destaque visual.

3. **🪪 Perícia / CPF (Scanner de Documentos, Finanças, PIX, E-mails e Evidências)**:
   - **`🪪 CPFs`**: Varre todas as conversas aplicando o **algoritmo oficial Módulo-11 de validação dos dígitos verificadores do CPF** (modos *Inteligente*, *Estrito* e *Amplo*).
   - **`📄 RG/CNH/Docs`**: Localiza documentos de identificação e valida **CNPJs com cálculo oficial Módulo-11 dos dígitos verificadores**.
   - **`💰 Bancos/R$`**: Rastreia valores monetários (`R$`), agências/contas, instituições financeiras, boletos, PIX e **chaves aleatórias PIX (EVP UUID)**.
   - **`📧 E-mails`**: Extrai endereços de e-mail enviados nas conversas.
   - **`⭐ Evidências (N)`**: Lista todas as mensagens e mídias marcadas pelo perito com suas anotações.

4. **🔗 Links (Extração de URLs)**:
   - Lista todas as mensagens contendo endereços web (`http://`, `https://`, `www.`), permitindo filtrar por domínio, abrir a URL ou saltar para a mensagem na conversa.

5. **🎵🖼️ Mídias (Galeria, Hashes SHA-256, Propriedades, EXIF e GPS)**:
   - Filtra por **Todas**, **🖼️ Fotos**, **🎵 Áudios**, **🎬 Vídeos** e **📍 GPS**, alternando entre **✅ Presentes na pasta Media** e **🗄️ Todos no Banco**.
   - Exibe o hash **SHA-256** completo de cada arquivo com botão **📋 Copiar** e modal **🔍 Propriedades / Localização** contendo mapa interativo OpenStreetMap, coordenadas GPS, metadados EXIF, resolução em pixels e cabeçalho binário real.

6. **🏆 Rankings (Quem Mandou Mais Mensagens, Mais Mídias e Sub-áreas por Tipo de Mídia)**:
   - Alterna entre **`👤 Por Remetente (Quem enviou)`** e **`💬 Por Conversa / Grupo`**, permitindo incluir ou ocultar **`Você (Titular do Aparelho)`**.
   - Rankeia com 1 clique por: **✉️ Mais Mensagens**, **📎 Mais Mídias (Total)**, **💾 Mídias no Disco** e pelas sub-áreas **🖼️ Fotos**, **🎵 Áudios**, **🎬 Vídeos**, **📍 Localizações GPS** e **👤 Contatos (vCard)**.

7. **👤 Contatos**:
   - Pesquisa todos os registros da agenda (`Contacts.sqlite` no iOS ou `wa.db` / `wa_contacts` no Android) por nome, telefone, JID ou status, com botão para abrir a conversa correspondente.

---

## 🔄 Como Trocar os Arquivos para Analisar Outro Caso (iOS ou Android)

1. **Pela Interface Web em Tempo Real**: Clique em **📁 Trocar Pasta / Arquivos** no canto superior direito da tela, clique em **📂 Selecionar Pasta via Janela do Sistema** (ou informe o caminho da nova pasta) e clique em **Recarregar Dados**.
2. **Substituindo os Arquivos na Pasta de Dados**: Basta colocar os novos arquivos `.sqlite` (iOS) ou `.db` (Android) e a pasta `Media/` na pasta de dados do caso (ou na pasta pai `../`) e clicar em **Recarregar Dados**.

---

## 🛑 Como Desligar / Encerrar a Ferramenta com Segurança

- **Método 1 (Pela Interface Web — Windows e Linux)**: Clique no botão vermelho **`🛑 Desligar`** no canto superior direito da página e confirme.
- **Método 2 (Pelo Terminal / CMD / PowerShell)**: Pressione `Ctrl + C` na janela onde o servidor está rodando.
- **Método 3 (Via Linha de Comando)**:
  - **Linux / macOS**: `pkill -f "app.py"`
  - **Windows (PowerShell)**: `Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*app.py*" } | ForEach-Object { Stop-Process $_.ProcessId }`

---

**Desenvolvido e idealizado por Rafael Brown** — Ferramenta de Apoio à Perícia Digital e Ciência de Dados Forense.
