# Reprocessamento do ponto

Cada execução percorre a fila uma vez. Os ciclos normais incluem linhas novas e linhas com status **Não Tratado**. Para revisar apenas recusas, execute o comando da planilha desejada na raiz do projeto com o ambiente virtual ativo.

```sh
python -m orchestrators.smartsheet_dispatcher_ai --somente-nao-tratados
python -m orchestrators.smartsheet_dispatcher_pe --somente-nao-tratados
python -m orchestrators.smartsheet_dispatcher_temp --somente-nao-tratados
python -m orchestrators.smartsheet_dispatcher_he --somente-nao-tratados
```

Acrescente `--diagnostico` para contar as linhas sem abrir o portal nem enviar resultados. Para restringir uma revisão a uma lista fixa de recusas, use `--lote arquivo.json`. O arquivo contém o ID da planilha e os IDs das linhas, por exemplo `{"sheet_id":"42","rows":[17,18]}`. A rotina confere se cada linha ainda está marcada como **Não Tratado** antes de abrir o ponto.

Uma falha de leitura, de navegação ou de gravação é registrada por linha e o processamento continua. Quando o portal já retornou um resultado e o Smartsheet falhou, o arquivo em `storage/temporarios_pendentes` permite reenviar o resultado no próximo ciclo sem repetir o lançamento. Esse diretório é compartilhado pelos fluxos e pode ser definido em `TEMPORARIOS_PENDING_DIR`. Preserve-o entre execuções.

No resumo, **Tratado** conta confirmações e **Não Tratado** conta recusas. A contagem de sincronizações inclui atualizações dos dois tipos. Linhas sem regra, sem confirmação ou alteradas durante a revisão ficam separadas no resumo. Em caso de falha de gravação local, confira a jornada antes de repetir o processamento.
