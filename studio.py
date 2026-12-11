import csv
import os
import re
from datetime import datetime
from typing import Dict, List

import google.generativeai as genai
import networkx as nx
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from google.generativeai import GenerativeModel

from main import DatabaseManager, _quote_ident


def init_session_state():
    if 'db_manager' not in st.session_state:
        st.session_state.db_manager = DatabaseManager()
    if 'current_page' not in st.session_state:
        st.session_state.current_page = 'Overview'
    if 'messages' not in st.session_state:
        st.session_state.messages = []
    if 'last_generated_sql' not in st.session_state:
        st.session_state.last_generated_sql = ''


def render_sidebar():
    st.sidebar.title("MyDB Studio")
    pages = ['Overview', 'Branches', 'Tables', 'Migrations', 'History', 'Ask Gemini']
    st.session_state.current_page = st.sidebar.radio("Navigation", pages)

    dbm = st.session_state.db_manager
    dbm.config = dbm._load_config()
    st.sidebar.markdown("---")
    st.sidebar.markdown(f"**Engine:** `{dbm.config.get('engine', 'mysql')}`")
    st.sidebar.markdown(f"**Current Branch:** `{dbm.config['current_branch']}`")


def render_overview_page():
    st.title("Database Overview")
    dbm = st.session_state.db_manager

    if dbm.connect():
        dbm._close_connection()
        st.success(f"Database Connection Active (Engine: {dbm.config.get('engine', 'mysql')})")
    else:
        st.error("Database Connection Failed. Check your configuration below or in `.mydb/config.json`.")

    branches = dbm.config['branches']
    tables = dbm.get_tables()

    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric("Total Branches", len(branches))
    with col2:
        st.metric("Current Branch", dbm.config['current_branch'])
    with col3:
        st.metric("Tables in Branch", len(tables))

    branch_data = []
    for branch_name, branch_info in branches.items():
        created_at = datetime.fromisoformat(branch_info['created_at'])
        branch_data.append({
            'Branch': branch_name,
            'Created At': created_at,
            'End Date': datetime.now()
        })

    df = pd.DataFrame(branch_data)
    if not df.empty:
        fig = px.timeline(df, x_start="Created At", x_end="End Date", y="Branch", title="Branch Creation Timeline")
        st.plotly_chart(fig, use_container_width=True)

    st.markdown("---")
    with st.expander("Database Engine Settings"):
        engine_choice = st.radio(
            "Select Engine",
            ["sqlite", "mysql"],
            index=0 if dbm._is_sqlite() else 1,
            horizontal=True
        )
        if engine_choice == "sqlite":
            sqlite_db = st.text_input("SQLite Database Name", value=dbm.config['connection'].get('database', 'mydb'))
            if st.button("Switch to Local SQLite"):
                if dbm.setup_sqlite(database=sqlite_db):
                    st.success("Switched to local SQLite engine.")
                    st.rerun()
        else:
            c1, c2 = st.columns(2)
            with c1:
                host = st.text_input("MySQL Host", value=dbm.config['connection'].get('host', 'localhost'))
                port = st.number_input("MySQL Port", value=int(dbm.config['connection'].get('port', 3306)), step=1)
                database = st.text_input("MySQL Database", value=dbm.config['connection'].get('database', 'mydb'))
            with c2:
                user = st.text_input("MySQL User", value=dbm.config['connection'].get('user', 'root'))
                password = st.text_input("MySQL Password", type="password")
            if st.button("Connect & Save MySQL"):
                if dbm.setup_mysql(host, int(port), user, password, database):
                    st.success("Connected and saved MySQL settings.")
                    st.rerun()
                else:
                    st.error("Failed to connect to MySQL server.")


def render_branches_page():
    st.title("Branch Management")
    dbm = st.session_state.db_manager

    if not dbm.connect():
        st.error("Database Connection Failed")
        return
    dbm._close_connection()

    col1, col2 = st.columns(2)

    with col1:
        st.subheader("Create New Branch")
        new_branch_name = st.text_input("Branch Name")
        if st.button("Create Branch"):
            if new_branch_name:
                if dbm.create_branch(new_branch_name.strip()):
                    st.success(f"Created branch: {new_branch_name.strip()}")
                    st.rerun()
                else:
                    st.error("Failed to create branch (already exists or invalid name).")

    with col2:
        st.subheader("Switch Branch")
        branches = list(dbm.config['branches'].keys())
        current_idx = branches.index(dbm.config['current_branch']) if dbm.config['current_branch'] in branches else 0
        selected_branch = st.selectbox("Select Branch", branches, index=current_idx)
        if st.button("Switch"):
            if dbm.switch_branch(selected_branch):
                st.success(f"Switched to branch: {selected_branch}")
                st.rerun()
            else:
                st.error("Failed to switch branch")

    st.markdown("---")
    col3, col4 = st.columns(2)

    with col3:
        st.subheader("Merge Branch")
        branches = list(dbm.config['branches'].keys())
        if len(branches) >= 2:
            src_branch = st.selectbox("Source Branch", branches, key="merge_src")
            tgt_branch = st.selectbox("Target Branch", branches, key="merge_tgt")
            if st.button("Merge Branches"):
                success, msg = dbm.merge_branch(src_branch, tgt_branch)
                if success:
                    st.success(msg)
                else:
                    st.error(msg)
        else:
            st.info("Create at least two branches to merge.")

    with col4:
        st.subheader("Delete Branch")
        deletable = [b for b in dbm.config['branches'].keys() if b != 'main' and b != dbm.config['current_branch']]
        if deletable:
            del_branch = st.selectbox("Branch to Delete", deletable, key="del_branch")
            if st.button("Delete Branch"):
                if dbm.delete_branch(del_branch):
                    st.success(f"Deleted branch: {del_branch}")
                    st.rerun()
                else:
                    st.error("Failed to delete branch")
        else:
            st.info("No deletable branches (cannot delete 'main' or the active branch).")

    st.markdown("---")
    st.subheader("Branch Structure")
    branches = dbm.config['branches']
    if branches:
        G = nx.DiGraph()
        for branch_name, branch_info in branches.items():
            G.add_node(branch_name)
            parent = branch_info.get('created_from')
            if parent and parent in branches:
                G.add_edge(parent, branch_name)

        pos = nx.spring_layout(G, seed=42)
        edge_x, edge_y = [], []
        for edge in G.edges():
            x0, y0 = pos[edge[0]]
            x1, y1 = pos[edge[1]]
            edge_x.extend([x0, x1, None])
            edge_y.extend([y0, y1, None])

        edge_trace = go.Scatter(
            x=edge_x, y=edge_y,
            line=dict(width=1, color='#888'),
            hoverinfo='none',
            mode='lines'
        )

        node_x, node_y, node_text, node_colors = [], [], [], []
        for node in G.nodes():
            x, y = pos[node]
            node_x.append(x)
            node_y.append(y)
            node_text.append(node)
            node_colors.append('#2ca02c' if node == dbm.config['current_branch'] else '#1f77b4')

        node_trace = go.Scatter(
            x=node_x, y=node_y,
            mode='markers+text',
            hoverinfo='text',
            text=node_text,
            textposition="top center",
            marker=dict(size=22, color=node_colors, line_width=2)
        )

        fig = go.Figure(
            data=[edge_trace, node_trace],
            layout=go.Layout(
                showlegend=False,
                hovermode='closest',
                margin=dict(b=20, l=20, r=20, t=20),
                xaxis=dict(showgrid=False, zeroline=False, showticklabels=False),
                yaxis=dict(showgrid=False, zeroline=False, showticklabels=False)
            )
        )
        st.plotly_chart(fig, use_container_width=True)


def render_tables_page():
    st.title("Table Management")
    dbm = st.session_state.db_manager

    if not dbm.connect():
        st.error("Database Connection Failed")
        return
    dbm._close_connection()

    col1, col2 = st.columns(2)

    with col1:
        st.subheader("Create New Table")
        table_name = st.text_input("Table Name")
        placeholder_cols = (
            "id INTEGER PRIMARY KEY AUTOINCREMENT\nname TEXT NOT NULL\nemail TEXT UNIQUE"
            if dbm._is_sqlite()
            else "id INT PRIMARY KEY AUTO_INCREMENT\nname VARCHAR(100) NOT NULL\nemail VARCHAR(100) UNIQUE"
        )
        columns_text = st.text_area(
            "Column Definitions (one per line: column_name datatype [constraints])",
            placeholder=placeholder_cols,
            height=150
        )

        if st.button("Create Table"):
            if table_name and columns_text:
                columns = [col.strip() for col in columns_text.split('\n') if col.strip()]
                if dbm.create_table(table_name.strip(), columns):
                    st.success(f"Created table: {table_name.strip()}")
                    st.rerun()
                else:
                    st.error("Failed to create table")
            else:
                st.warning("Please enter both table name and column definitions.")

    tables = dbm.get_tables()
    with col2:
        st.subheader("Inspect & Drop Table")
        if tables:
            selected_table = st.selectbox("Select Table", tables)
            c_btn1, c_btn2 = st.columns(2)
            with c_btn1:
                if st.button("Describe"):
                    df_desc = dbm.describe_table(selected_table)
                    if df_desc is not None:
                        st.dataframe(df_desc, use_container_width=True)
                    else:
                        st.error("Failed to describe table")
            with c_btn2:
                if st.button("Preview Rows"):
                    try:
                        cols, rows, _ = dbm.execute_query(f"SELECT * FROM {_quote_ident(selected_table)} LIMIT 100")
                        if rows:
                            st.dataframe(pd.DataFrame(rows, columns=cols), use_container_width=True)
                        else:
                            st.info("Table is empty.")
                    except Exception as e:
                        st.error(f"Error reading table: {e}")

            if st.button("Drop Selected Table"):
                if dbm.drop_table(selected_table):
                    st.success(f"Dropped table: {selected_table}")
                    st.rerun()
                else:
                    st.error("Failed to drop table")
        else:
            st.info("No tables found in current branch")

    st.markdown("---")
    st.subheader("Export and Import Data")
    col3, col4 = st.columns(2)

    with col3:
        st.write("Export Table Data")
        if tables:
            export_table = st.selectbox("Select Table to Export", tables, key="export_table")
            export_format = st.selectbox("Format", ["csv", "pdf"], key="export_format")
            export_file_name = st.text_input("Export File Path (optional)", key="export_file_name")

            if st.button("Export Data"):
                target_path = export_file_name.strip() or None
                success, result = dbm.export_data(export_table, target_path, export_format)
                if success:
                    st.success(f"Data exported successfully to: {result}")
                    mime = "text/csv" if export_format == "csv" else "application/pdf"
                    with open(result, "rb") as file:
                        st.download_button(
                            label="Download Exported Data",
                            data=file.read(),
                            file_name=os.path.basename(result),
                            mime=mime
                        )
                else:
                    st.error(result)
        else:
            st.info("No tables available for export")

    with col4:
        st.write("Import Table Data")
        import_table = st.text_input("Table Name to Import Into")
        uploaded_file = st.file_uploader("Choose a CSV file to import", type="csv")
        create_if_not_exists = st.checkbox("Create table if it doesn't exist")

        if uploaded_file is not None and st.button("Import Data"):
            if not import_table.strip():
                st.warning("Please enter a target table name.")
            else:
                temp_path = os.path.join(".mydb", "temp_import.csv")
                os.makedirs(".mydb", exist_ok=True)
                try:
                    with open(temp_path, "wb") as f:
                        f.write(uploaded_file.getbuffer())
                    success, message = dbm.import_data(import_table.strip(), temp_path, create_if_not_exists)
                    if success:
                        st.success(message)
                        st.rerun()
                    else:
                        st.error(message)
                finally:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)


def render_migrations_page():
    st.title("Migration Management")
    dbm = st.session_state.db_manager

    if not dbm.connect():
        st.error("Database Connection Failed")
        return
    dbm._close_connection()

    col1, col2 = st.columns(2)

    with col1:
        st.subheader("Create Migration")
        migration_name = st.text_input("Migration Name")
        migration_desc = st.text_area("Migration Description")

        st.info(
            "Creates migration files under `migrations/<branch>/XXXX_<name>/up.sql` and `down.sql`."
        )

        if st.button("Create Migration"):
            if migration_name.strip():
                if dbm.create_migration(migration_name.strip(), migration_desc):
                    st.success(f"Created migration: {migration_name.strip()}")
                    st.rerun()
                else:
                    st.error("Failed to create migration")
            else:
                st.warning("Please enter a migration name.")

    with col2:
        st.subheader("Apply & Rollback Migrations")
        current_migration = dbm.get_current_migration()
        if current_migration >= 0:
            st.info(f"Current Applied Migration: {current_migration:04d}")
        else:
            st.info("No migrations applied yet.")

        col2_1, col2_2 = st.columns(2)
        with col2_1:
            if st.button("Apply Next Migration"):
                success, queries = dbm.apply_migration()
                if success:
                    st.success(f"Migration applied ({len(queries)} statement(s) executed)")
                    st.rerun()
                else:
                    st.error("Failed to apply migration (or none pending)")

        with col2_2:
            if st.button("Rollback Last Migration"):
                success, queries = dbm.migrate_down()
                if success:
                    st.success(f"Migration rolled back ({len(queries)} statement(s) executed)")
                    st.rerun()
                else:
                    st.error("Failed to rollback migration (or none applied)")

    st.markdown("---")
    st.subheader("Edit Migration SQL")
    branch = dbm.config['current_branch']
    branch_migrations = dbm.migration_manager.migrations.get(branch, [])
    if branch_migrations:
        mig_options = {f"{m['migration_number']:04d}_{m['name']} ({m['status']})": m['migration_number'] for m in branch_migrations}
        selected_label = st.selectbox("Select Migration to Edit", list(mig_options.keys()))
        mig_num = mig_options[selected_label]
        files = dbm._get_migration_files(branch, mig_num)
        if files:
            with open(files['up'], 'r', encoding='utf-8') as f:
                up_sql = f.read()
            with open(files['down'], 'r', encoding='utf-8') as f:
                down_sql = f.read()
            c_up, c_down = st.columns(2)
            with c_up:
                new_up = st.text_area("up.sql", value=up_sql, height=160, key=f"up_{branch}_{mig_num}")
            with c_down:
                new_down = st.text_area("down.sql", value=down_sql, height=160, key=f"down_{branch}_{mig_num}")
            if st.button("Save SQL Files"):
                with open(files['up'], 'w', encoding='utf-8') as f:
                    f.write(new_up)
                with open(files['down'], 'w', encoding='utf-8') as f:
                    f.write(new_down)
                st.success("Saved up.sql and down.sql.")

    st.markdown("---")
    st.subheader("Migration Status")
    success, result, current_migration = dbm.migration_status()
    if success:
        if isinstance(result, list):
            columns = ["Number", "Name", "Status", "Applied At", "Error"]
            df = pd.DataFrame(result, columns=columns)
            st.table(df)
        else:
            st.info(result)
    else:
        st.error(f"Error getting migration status: {result}")


def setup_genai(api_key: str) -> None:
    """Initialize the Gemini API with the provided key."""
    genai.configure(api_key=api_key)


def get_table_schema() -> Dict[str, List[str]]:
    """Get schema information for all tables in current branch."""
    dbm = st.session_state.db_manager
    tables = dbm.get_tables()
    schemas: Dict[str, List[str]] = {}
    for table in tables:
        df = dbm.describe_table(table)
        if df is not None and not df.empty:
            schemas[table] = [f"{row['Field']} ({row['Type']})" for _, row in df.iterrows()]
    return schemas


def auto_analyze_tables() -> None:
    """Automated analysis of database tables."""
    dbm = st.session_state.db_manager
    schemas = get_table_schema()
    if not schemas:
        st.warning("No tables found in the current branch.")
        return

    st.write("**Automated Table Analysis**")
    for table, columns in schemas.items():
        with st.expander(f"Analysis for {table}"):
            try:
                _, count_rows, _ = dbm.execute_query(f"SELECT COUNT(*) FROM {_quote_ident(table)}")
                row_count = count_rows[0][0] if count_rows else 0

                col1, col2 = st.columns(2)
                with col1:
                    st.metric("Total Rows", row_count)
                    st.write("**Columns:**")
                    for col in columns:
                        st.write(f"- {col}")

                with col2:
                    df_desc = dbm.describe_table(table)
                    numeric_types = ('int', 'integer', 'decimal', 'numeric', 'float', 'double', 'real')
                    numeric_cols = [
                        row['Field']
                        for _, row in df_desc.iterrows()
                        if any(t in str(row['Type']).lower() for t in numeric_types)
                    ]
                    if numeric_cols and row_count > 0:
                        st.write("**Numeric Column Statistics:**")
                        for col_name in numeric_cols:
                            q_col = _quote_ident(col_name)
                            _, stats_rows, _ = dbm.execute_query(
                                f"SELECT MIN({q_col}), MAX({q_col}), AVG({q_col}) FROM {_quote_ident(table)}"
                            )
                            if stats_rows and stats_rows[0]:
                                min_v, max_v, avg_v = stats_rows[0]
                                avg_fmt = round(float(avg_v), 2) if avg_v is not None else 'N/A'
                                st.write(f"*{col_name}*: Min={min_v}, Max={max_v}, Avg={avg_fmt}")
            except Exception as e:
                st.error(f"Error analyzing table {table}: {str(e)}")


def _clean_sql_output(text: str) -> str:
    """Strip markdown code fences from generated SQL."""
    cleaned = re.sub(r'^```(?:sql)?\s*', '', text.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*```$', '', cleaned.strip())
    return cleaned.strip()


def sql_chat_assistant(user_input: str, schema_context: str, model_name: str, dialect: str) -> str:
    """Generate SQL queries based on user input using Gemini."""
    model = GenerativeModel(model_name)
    prompt = f"""
    As a {dialect} SQL expert, help me write a SQL query based on the following schema:
    {schema_context}

    User request: {user_input}

    Provide only the SQL query without any explanation or markdown fences.
    Ensure to wrap table and column names in backticks.
    """
    try:
        response = model.generate_content(prompt)
        return _clean_sql_output(response.text)
    except Exception as e:
        return f"Error generating SQL: {str(e)}"


def render_ask_gemini_page():
    st.title("Ask Gemini")
    dbm = st.session_state.db_manager

    debug_mode = st.sidebar.checkbox("Debug Mode", value=False)
    model_name = st.sidebar.selectbox(
        "Gemini Model",
        ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-1.5-flash"],
        index=0
    )
    api_key = st.sidebar.text_input("Enter Gemini API Key", type="password")

    tab1, tab2 = st.tabs(["Auto Analyze", "SQL Assistant"])

    with tab1:
        st.header("Automated Database Analysis")
        if st.button("Run Analysis"):
            with st.spinner("Analyzing database..."):
                auto_analyze_tables()

    with tab2:
        st.header("SQL Query Assistant")
        if not api_key:
            st.warning("Enter your Gemini API key in the sidebar to generate SQL with Gemini.")
        else:
            setup_genai(api_key)

        schemas = get_table_schema()
        if schemas:
            schema_context = "Available tables and their columns:\n"
            for table, columns in schemas.items():
                schema_context += f"\n{table}:\n"
                for col in columns:
                    schema_context += f"- {col}\n"

            if debug_mode:
                st.sidebar.markdown("### Schema Context")
                st.sidebar.code(schema_context)

            for message in st.session_state.messages:
                with st.chat_message(message["role"]):
                    st.markdown(message["content"])

            if api_key:
                if prompt := st.chat_input("Describe the SQL query you need..."):
                    st.session_state.messages.append({"role": "user", "content": prompt})
                    dialect = "SQLite" if dbm._is_sqlite() else "MySQL"
                    with st.spinner("Generating SQL query..."):
                        generated = sql_chat_assistant(prompt, schema_context, model_name, dialect)
                    st.session_state.last_generated_sql = generated
                    st.session_state.messages.append({"role": "assistant", "content": f"```sql\n{generated}\n```"})
                    st.rerun()

            st.subheader("Run SQL Query")
            sql_to_run = st.text_area(
                "SQL Query (generated by Gemini or typed manually)",
                value=st.session_state.last_generated_sql,
                height=120
            )
            if st.button("Execute Query") and sql_to_run.strip():
                try:
                    cols, rows, rowcount = dbm.execute_query(sql_to_run.strip())
                    if cols:
                        st.dataframe(pd.DataFrame(rows, columns=cols), use_container_width=True)
                    else:
                        st.success(f"Query executed successfully (affected rows: {rowcount}).")
                except Exception as e:
                    st.error(f"Error executing query: {str(e)}")
        else:
            st.info("No tables found in current branch. Create a table first to inspect schema or generate queries.")


def render_history_page():
    st.title("Command History")
    dbm = st.session_state.db_manager

    limit = st.number_input("Number of entries to show", min_value=1, value=20)
    history_entries = dbm.history_manager.get_history(int(limit))

    if not history_entries:
        st.info("No history entries found.")
    else:
        columns = ["Timestamp", "Status", "Command", "Details", "Error/SQL Query"]
        df = pd.DataFrame(history_entries, columns=columns)
        st.dataframe(df, use_container_width=True)


def main():
    st.set_page_config(
        page_title="MyDB Studio",
        layout="wide"
    )

    init_session_state()
    render_sidebar()

    page = st.session_state.current_page
    if page == 'Overview':
        render_overview_page()
    elif page == 'Branches':
        render_branches_page()
    elif page == 'Tables':
        render_tables_page()
    elif page == 'Migrations':
        render_migrations_page()
    elif page == 'History':
        render_history_page()
    elif page == 'Ask Gemini':
        render_ask_gemini_page()


if __name__ == "__main__":
    main()
