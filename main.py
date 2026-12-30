#!/usr/bin/env python3
"""
KARMA Main Entry Point

This script provides an easy way to run the KARMA pipeline on documents
with sensible defaults and comprehensive output.
"""

import os
import sys

# os.environ["HTTP_PROXY"] = "http://proxy.huawei.com:8080"
# os.environ["HTTPS_PROXY"] = "http://proxy.huawei.com:8080"

import argparse
import csv
from pathlib import Path
from datetime import datetime

import httpx

# Edit this one value to switch API providers.
# 0: current KARMA_* configuration using Chat Completions.
# 1: KARMA_PROXY_API_* configuration using the Responses API.
API_MODE = 0

# Add the karma package to Python path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from karma import KARMAPipeline
from karma.config import create_default_config
from karma.core.run_artifacts import load_baseline


def get_active_api_config():
    """Return the credentials and API format selected by ``API_MODE``."""
    if API_MODE == 0:
        return {
            "name": "current Chat Completions configuration",
            "api_key": os.getenv("KARMA_API_KEY", ""),
            "base_url": os.getenv("KARMA_BASE_URL", "https://api.modelarts-maas.com/v2"),
            "model": os.getenv("KARMA_MODEL", "deepseek-v4-flash"),
            "api_mode": "chat_completions",
        }
    if API_MODE == 1:
        return {
            "name": "proxy Responses configuration",
            "api_key": os.getenv("KARMA_PROXY_API_KEY", ""),
            "base_url": os.getenv("KARMA_PROXY_BASE_URL", ""),
            "model": os.getenv("KARMA_PROXY_MODEL", ""),
            "api_mode": "responses",
        }
    raise ValueError("API_MODE must be 0 (Chat Completions) or 1 (Responses)")


def build_http_client():
    """Build the HTTP client for the configured API, with proxy/TLS overrides."""
    verify = os.getenv("KARMA_SSL_VERIFY", "1") != "0"
    if not verify:
        print("WARNING: KARMA_SSL_VERIFY=0; TLS certificate verification is disabled")
    return httpx.Client(
        proxy=os.getenv("KARMA_PROXY") or None,
        verify=verify,
        timeout=httpx.Timeout(600.0, connect=30.0),
        trust_env=False,
    )


def save_relationships_to_csv(result, csv_path, integration_threshold):
    """Save all extracted relationships to CSV with scores and pass/fail status."""
    with open(csv_path, 'w', newline='', encoding='utf-8') as csvfile:
        fieldnames = [
            'head_entity', 'relation', 'tail_entity',
            'confidence', 'clarity', 'relevance',
            'integration_score', 'passed_integration',
            'source_stage', 'processing_notes'
        ]

        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()

        # Collect all relationships from different stages
        all_relationships = []

        # Add relationships from each stage
        stages = [
            ('relationships', 'after_revision'),
            # ('aligned_triples', 'after_alignment'),
            ('final_triples', 'after_conflict_resolution'),
            ('integrated_triples', 'integrated_final')
        ]

        for attr_name, stage_name in stages:
            if hasattr(result, attr_name):
                rels = getattr(result, attr_name)
                if rels:
                    for rel in rels:
                        all_relationships.append((rel, stage_name))

        # Remove duplicates while preserving the latest stage
        unique_relationships = {}
        stage_priority = {
            'after_revision': 1,
            'after_alignment': 2,
            'after_conflict_resolution': 3,
            'integrated_final': 4
        }

        for rel, stage in all_relationships:
            key = f"{rel.head.lower()}_{rel.relation.lower()}_{rel.tail.lower()}"
            if key not in unique_relationships or stage_priority[stage] > stage_priority[unique_relationships[key][1]]:
                unique_relationships[key] = (rel, stage)

        # Write relationships to CSV
        for rel, stage in unique_relationships.values():
            integration_score = 0.5 * rel.confidence + 0.25 * rel.clarity + 0.25 * rel.relevance
            passed_integration = integration_score >= integration_threshold

            if stage == 'integrated_final':
                notes = "Successfully integrated into knowledge graph"
            elif stage == 'after_conflict_resolution':
                notes = "Passed conflict resolution but failed final evaluation"
            elif stage == 'after_alignment':
                notes = "Passed schema alignment but failed conflict resolution or evaluation"
            elif stage == 'after_revision':
                notes = "Revision candidate not retained by downstream stages"
            else:
                notes = "Failed early in pipeline"

            writer.writerow({
                'head_entity': rel.head,
                'relation': rel.relation,
                'tail_entity': rel.tail,
                'confidence': f"{rel.confidence:.3f}",
                'clarity': f"{rel.clarity:.3f}",
                'relevance': f"{rel.relevance:.3f}",
                'integration_score': f"{integration_score:.3f}",
                'passed_integration': 'YES' if passed_integration else 'NO',
                'source_stage': stage,
                'processing_notes': notes
            })

    return len(unique_relationships)


def main():
    """Main execution function."""
    try:
        active_api = get_active_api_config()
    except ValueError as error:
        print(f"Error: {error}")
        return 1

    parser = argparse.ArgumentParser(
        description="KARMA: Multi-Agent Knowledge Graph Enrichment",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Process a PDF with default settings
  python main.py document.pdf

  # Process with custom API key and model
  python main.py document.pdf --api-key YOUR_KEY --model gpt-4

  # Process with custom thresholds
  python main.py document.pdf --relevance-threshold 0.3 --integration-threshold 0.7

  # Specify output directory
  python main.py document.pdf --output-dir results/experiment1
        """
    )
    parser.add_argument(
        '--input',
        default=None,
        help='Input document path (PDF, text file, or JSON document collection)'
    )
    parser.add_argument('--api-key',
                       default=active_api['api_key'],
                       help='OpenAI API key (default: from KARMA_API_KEY env var / .env)')
    parser.add_argument('--model', default=active_api['model'], help='Model to use')
    parser.add_argument('--relevance-threshold', type=float, default=0.2, help='Relevance threshold (default: 0.2)')
    parser.add_argument('--integration-threshold', type=float, default=None, help='Integration threshold (default: 0; revise inherits baseline)')
    parser.add_argument('--output-dir', default='result.json', help='Output directory (default: karma_output)')
    parser.add_argument('--domain', default='biomedical', help='Domain context (default: biomedical)')
    parser.add_argument('--verbose', '-v', action='store_true', help='Verbose output')
    parser.add_argument('--stage', choices=('full', 'baseline', 'revise'), default='full',
                        help='full: two rounds; baseline: round 1 only; revise: split saved baseline and postprocess')
    parser.add_argument('--baseline', help='Baseline JSON path (input for revise; optional output for baseline/full)')
    parser.add_argument('--limit', type=int, help='Run the first N selected documents')
    parser.add_argument('--doc-ids', nargs='+', help='Select document IDs from the source JSON or baseline package')

    parser.add_argument('--task', choices=('open', 'instructie'), default='open')
    parser.add_argument('--skip-revise-entities', action='store_true', help='Use frozen candidates during feedback')
    parser.add_argument('--reuse-compare', help='Reuse diagnoses from a matching complete InstructIE manifest')
    parser.add_argument('--resume', action='store_true', help='Continue a matching InstructIE run')
    parser.add_argument('--schema', help='Chinese InstructIE schema JSON (revise otherwise uses frozen schema)')
    parser.add_argument('--subset', choices=('dev', 'holdout'), help='Select IDs from a prepared InstructIE split')
    parser.add_argument('--splits', help='InstructIE split ID file, defaults to the shipped splits.json')
    parser.add_argument('--max-rounds', type=int, default=1,
                        help='Maximum InstructIE feedback rounds (default: 1; >1 writes round_1..round_N/ snapshots)')
    parser.add_argument('--gold', help='Gold JSONL path for dev-set multi-round early stopping (requires --max-rounds > 1)')
    parser.add_argument('--min-gain', type=float, default=0.01,
                        help='Minimum full-strict P or F1 gain to continue another round (default: 0.01 = 1pp)')
    parser.add_argument('--feedback-scope', choices=('sentence', 'document'), help='Feedback request scope')
    parser.add_argument('--enable-triple-splitting', action='store_true', help='Run the optional splitting agent before feedback')
    parser.add_argument('--text-scope', choices=('sentence', 'document'), help='Reconstruction/comparison request scope')
    args = parser.parse_args()

    # Validate input file
    if args.stage == 'revise' and not args.baseline:
        parser.error('--stage revise requires --baseline')
    if args.limit is not None and args.limit <= 0:
        parser.error('--limit must be positive')
    if args.max_rounds < 1:
        parser.error('--max-rounds must be positive')
    if args.min_gain < 0:
        parser.error('--min-gain must be non-negative')
    if args.task == 'instructie':
        from openai import OpenAI
        from karma.agents.instructie.agent import InstructIEAgent
        from karma.core.instructie import DATA, read_json, run
        if args.enable_triple_splitting or 'sentence' in (args.feedback_scope, args.text_scope):
            parser.error('InstructIE uses whole documents and skips triple splitting')
        if args.splits and not args.subset:
            parser.error('--splits requires --subset')
        if args.max_rounds > 1 and args.stage == 'baseline':
            parser.error('--max-rounds > 1 requires --stage revise or full')
        if args.gold and args.max_rounds == 1:
            parser.error('--gold requires --max-rounds > 1')
        if not args.api_key or not active_api['base_url'] or not args.model:
            parser.error('Configure the selected API key, URL and model')
        try:
            ids = args.doc_ids
            if args.subset:
                selected = read_json(args.splits or DATA / 'splits.json')[args.subset]
                if args.stage == 'revise':
                    frozen = {d['doc_id'] for d in read_json(args.baseline)['documents']}
                    selected = [key for key in selected if key in frozen]
                if ids and not set(ids).issubset(selected):
                    raise ValueError('Selected IDs are outside the requested subset')
                ids = ids or selected
            with OpenAI(api_key=args.api_key, base_url=active_api['base_url'], max_retries=0,
                        http_client=build_http_client()) as client:
                agent = InstructIEAgent(client, args.model)
                agent.api_mode = active_api['api_mode']
                info = run(agent, source=args.input or DATA / 'documents.json', output=args.output_dir,
                           stage=args.stage, baseline=args.baseline, schema_path=args.schema,
                           doc_ids=ids, limit=args.limit, threshold=args.integration_threshold, resume=args.resume,
                           skip_review=args.skip_revise_entities, compare_manifest=args.reuse_compare,
                           max_rounds=args.max_rounds, gold_path=args.gold, min_gain=args.min_gain)
            if args.max_rounds > 1:
                print(
                    f"InstructIE {args.stage} (multi-round): {info['completed_rounds']}/{args.max_rounds} rounds, "
                    f"stopped_reason={info['stopped_reason']}, best_round={info['best_round']}, complete={info['complete']}"
                )
                print(Path(args.output_dir) / '_rounds_summary.json')
            else:
                print(f"InstructIE {args.stage}: {len(info['documents'])} documents, complete={info['complete']}")
                print(Path(args.output_dir) / '_run_manifest.json')
            return 0 if info['complete'] else 1
        except (ValueError, OSError, KeyError, TypeError) as exc:
            print(f'InstructIE error: {exc}')
            return 1
    if (args.skip_revise_entities or args.reuse_compare or args.resume or args.schema or args.subset or args.splits
            or args.max_rounds != 1 or args.gold):
        parser.error('--schema, --subset, --splits, --max-rounds and --gold require --task instructie')
    args.input = args.input or 'data/benchie-main/11.13 input/benchie_zh_time_place_80.json'
    args.feedback_scope = args.feedback_scope or 'sentence'
    args.text_scope = args.text_scope or 'sentence'
    input_path = Path(args.baseline if args.stage == 'revise' else args.input)
    if not input_path.exists():
        print(f"❌ Error: Input file not found: {input_path}")
        return 1

    if args.stage == 'revise':
        try:
            baseline_config = load_baseline(input_path)['config']
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f'Invalid baseline: {exc}')
            return 1
        saved_threshold = baseline_config['integration_threshold']
        if args.integration_threshold is not None and args.integration_threshold != saved_threshold:
            print('Revision must use the baseline integration threshold; omit --integration-threshold.')
            return 1
        args.integration_threshold = saved_threshold
    elif args.integration_threshold is None:
        args.integration_threshold = 0

    if not args.api_key or not active_api['base_url'] or not args.model:
        print("Error: selected API mode is missing its API key, base URL, or model configuration")
        return 1

    # Setup output directory
    output_dir = Path(args.output_dir)
    if output_dir.exists() and not output_dir.is_dir():
        print('Output path must be a directory.')
        return 1
    if args.stage != 'full' and output_dir.exists() and any(output_dir.iterdir()):
        print('Output directory must be empty for baseline/revise; choose a new experiment directory.')
        return 1
    output_dir.mkdir(parents=True, exist_ok=True)

    print("🚀 KARMA Knowledge Graph Enrichment Pipeline")
    print("=" * 60)
    print(f"📄 Input: {input_path}")
    print(f"🔌 API mode: {API_MODE} ({active_api['name']})")
    print(f"🤖 Model: {args.model}")
    print(f"📊 Relevance threshold: {args.relevance_threshold}")
    print(f"📊 Integration threshold: {args.integration_threshold}")
    print(f"📁 Output directory: {output_dir}")
    print(f"🕒 Started at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    try:
        # Create configuration
        config = create_default_config(api_key=args.api_key)
        config.model.base_url = active_api['base_url']
        config.model.name = args.model
        config.pipeline.feedback_scope = args.feedback_scope
        config.pipeline.text_scope = args.text_scope
        if args.enable_triple_splitting:
            config.pipeline.enable_triple_splitting = True
        config.pipeline.relevance_threshold = args.relevance_threshold
        config.pipeline.integration_threshold = args.integration_threshold

        # Initialize pipeline
        print("🔧 Initializing KARMA pipeline...")
        pipeline = KARMAPipeline.from_config(config, api_mode=active_api['api_mode'])
        # Full runs retain the existing dump location. Split runs keep all output together.
        if args.stage != 'full':
            pipeline.evaluator_agent._dump_dir = output_dir / 'details'
            pipeline.evaluator_agent._dump_dir.mkdir(parents=True, exist_ok=True)
        baseline_path = args.baseline
        if args.stage == 'baseline' and baseline_path is None:
            baseline_path = output_dir / 'baseline.json'

        # Process document
        print(f"📖 Processing document: {input_path.name}")
        print("⏳ This may take several minutes...")

        result = pipeline.process_document(
            input_path,
            domain=args.domain,
            relevance_threshold=args.relevance_threshold,
            stage=args.stage, baseline_path=baseline_path,
            doc_ids=args.doc_ids, limit=args.limit,
        )

        print(f'Baseline package: {pipeline.last_baseline_path}')
        print(f'Evaluation/audit directory: {pipeline.evaluator_agent._dump_dir}')

        print("✅ Processing completed successfully!")
        print("=" * 60)

        # Display results summary
        print("📊 PROCESSING RESULTS:")
        if isinstance(result.raw_text, list):
            print("   Stage counts below describe the last document; the knowledge graph includes all documents.")
        print(f"   📝 Text segments: {len(result.segments)}")
        print(f"   ✨ Relevant segments: {len(result.relevant_segments)}")
        print(f"   📄 Summaries: {len(result.summaries)}")
        print(f"   🏷️  Candidate entities (round 1 / reviewed): {len(result.initial_entities)} / {len(result.revised_entities)}")
        print(f"   🏷️  Final graph entities: {len(result.entities)}")
        print(f"   🔗 Initial relationships: {len(result.initial_relationships)}")
        print(f"   ✅ Final integrated triples: {len(result.integrated_triples)}")
        print(f"   ⏱️  Total processing time: {result.metrics.processing_time:.2f} seconds")

        # Save all results
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # 1. Save all relationships to CSV
        csv_path = output_dir / f"all_relationships_{timestamp}.csv"
        total_rels = save_relationships_to_csv(result, csv_path, args.integration_threshold)

        passed_count = len(result.integrated_triples)
        failed_count = total_rels - passed_count
        success_rate = (passed_count / total_rels * 100) if total_rels > 0 else 0

        print(f"\n📊 RELATIONSHIP ANALYSIS:")
        print(f"   📋 Total relationships extracted: {total_rels}")
        print(f"   ✅ Passed integration: {passed_count}")
        print(f"   ❌ Failed integration: {failed_count}")
        print(f"   📈 Success rate: {success_rate:.1f}%")
        print(f"   💾 Detailed CSV saved: {csv_path}")

        # 2. Export knowledge graph
        kg_path = output_dir / f"knowledge_graph_{timestamp}.json"
        pipeline.export_knowledge_graph(kg_path)
        print(f"   💾 Knowledge graph saved: {kg_path}")

        # 3. Save intermediate results
        intermediate_path = output_dir / f"intermediate_results_{timestamp}.json"
        result.save_to_file(intermediate_path)
        print(f"   💾 Intermediate results saved: {intermediate_path}")

        # Show sample results
        if result.entities and args.verbose:
            print(f"\n🏷️ SAMPLE ENTITIES:")
            entity_types = {}
            for entity in result.entities:
                entity_types[entity.entity_type] = entity_types.get(entity.entity_type, 0) + 1

            for entity_type, count in sorted(entity_types.items(), key=lambda x: x[1], reverse=True)[:5]:
                print(f"   {entity_type}: {count}")

        if result.integrated_triples and args.verbose:
            print(f"\n🔗 TOP KNOWLEDGE TRIPLES:")
            for i, triple in enumerate(result.integrated_triples[:5], 1):
                integration_score = 0.5 * triple.confidence + 0.25 * triple.clarity + 0.25 * triple.relevance
                print(f"   {i}. {triple.head} --[{triple.relation}]--> {triple.tail}")
                print(f"      Score: {integration_score:.3f} (C:{triple.confidence:.2f}, Cl:{triple.clarity:.2f}, R:{triple.relevance:.2f})")

        print(f"\n🎉 KARMA processing completed successfully!")
        print(f"📁 All outputs saved to: {output_dir}")
        return 0

    except Exception as e:
        print(f"❌ Error during processing: {str(e)}")
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
