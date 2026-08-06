from aggregator.graph_builder import GlobalGraphBuilder

g = GlobalGraphBuilder(max_nodes=2)
for i in range(5):
    g.update_node('node1', {
        'timestamp': 1.0 + i,
        'processes': [{'pid': 100 + i, 'name': f'p{i}', 'anomaly_score': 0.5}],
        'graph': {'edges': []},
    })
print('nodes', g.graph.number_of_nodes(), 'edges', g.graph.number_of_edges())
